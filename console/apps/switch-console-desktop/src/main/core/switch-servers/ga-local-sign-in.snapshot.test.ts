import { describe, expect, it } from 'vitest';
import { localProviderAuthPath } from './local-provider-sign-in';

/**
 * Which of the five GA providers Console can send this computer's own
 * sign-in for, as it was before the per-provider lists became capability
 * fields on the runtime registry. The expected value is the old one.
 */
describe('the GA five, as before provider capabilities became data', () => {
  it("sends this computer's sign-in for the same providers", () => {
    const GA = ['claude', 'codex', 'opencode', 'antigravity', 'cursor'];
    const sends = GA.filter((provider) => {
      try {
        return (
          localProviderAuthPath(provider as Parameters<typeof localProviderAuthPath>[0]) !== ''
        );
      } catch {
        return false;
      }
    });
    expect(sends).toEqual(['codex', 'opencode', 'antigravity']);
  });
});
