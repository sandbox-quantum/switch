import { describe, expect, it } from 'vitest';
import { agentProviders, providerSupport } from '@shared/core/providers/agent-provider-registry';
import { localProviderAuthPath } from './local-provider-sign-in';

const hasPath = (provider: string) => {
  try {
    return localProviderAuthPath(provider) !== '';
  } catch {
    return false;
  }
};

/**
 * Which of the five GA providers Console can send this computer's own
 * sign-in for, as it was before the per-provider lists became capability
 * fields on the runtime registry. The expected value is the old one.
 */
describe('the GA five, as before provider capabilities became data', () => {
  it("sends this computer's sign-in for the same providers", () => {
    const GA = ['claude', 'codex', 'opencode', 'antigravity', 'cursor'];
    const sends = GA.filter((provider) => providerSupport(provider).localSignIn);
    expect(sends).toEqual(['codex', 'opencode', 'antigravity']);
    expect(GA.filter(hasPath)).toEqual(['codex', 'opencode', 'antigravity']);
  });
});

describe("this computer's sign-in", () => {
  it('is read from a file for every provider that can send it, and only those', () => {
    for (const { id } of agentProviders())
      expect(hasPath(id), id).toBe(providerSupport(id).localSignIn);
  });
});
