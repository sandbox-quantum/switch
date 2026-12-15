import { noProviderSupport } from '@switch-console/chat-ui/model/provider-catalogue';
import { describe, expect, it } from 'vitest';
import { allFeatureFlagsOff, type FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import { PROVIDER_FLAGS, providerSupport, providerSupportOn } from './agent-provider-registry';

const off: FeatureFlags = allFeatureFlagsOff();
const on: FeatureFlags = { ...off, additional_agent_providers: true };

describe('providerSupportOn', () => {
  it('gives a flagged provider nothing on a server without its flag, as before its support was data', () => {
    for (const id of Object.keys(PROVIDER_FLAGS))
      expect(providerSupportOn(id, off), id).toEqual(noProviderSupport(id));
  });

  it('gives a flagged provider its support with the flag on', () => {
    for (const id of Object.keys(PROVIDER_FLAGS))
      expect(providerSupportOn(id, on), id).toEqual(providerSupport(id));
  });

  it('gives the GA providers their support whatever the flag', () => {
    for (const id of ['codex', 'opencode', 'cursor', 'antigravity']) {
      expect(providerSupportOn(id, off), id).toEqual(providerSupport(id));
      expect(providerSupportOn(id, on), id).toEqual(providerSupport(id));
    }
  });

  it('gives Claude Code its Bedrock login and box model logins only with the flag on', () => {
    expect(providerSupportOn('claude', on)).toEqual(providerSupport('claude'));
    const before = providerSupportOn('claude', off);
    expect(before.loginKinds).toEqual(['setup-token', 'api-key', 'vertex']);
    expect(before.cloud?.loginKinds).toEqual(['setup-token', 'api-key', 'vertex']);
    expect(before.cloud?.modelProviders).toEqual([]);
  });
});
