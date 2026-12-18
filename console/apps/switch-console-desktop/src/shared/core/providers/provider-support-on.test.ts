import { noProviderSupport } from '@switch-console/chat-ui/model/provider-catalogue';
import { describe, expect, it } from 'vitest';
import { allFeatureFlagsOff, type FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import {
  PROVIDER_FLAGS,
  providerSupport,
  providerSupportOn,
  providerSupportOnMachine,
} from './agent-provider-registry';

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
    for (const id of ['codex']) {
      expect(providerSupportOn(id, off), id).toEqual(providerSupport(id));
      expect(providerSupportOn(id, on), id).toEqual(providerSupport(id));
    }
  });

  it('gives Cursor an API key on a box only with the flag on, and on a machine either way', () => {
    expect(providerSupportOn('cursor', on)).toEqual(providerSupport('cursor'));
    const before = providerSupportOn('cursor', off);
    expect(before.loginKinds).toEqual(['api-key']);
    expect(before.cloud?.loginKinds).toEqual([]);
    expect(before.cloud?.browserSignIn).toBe(true);
  });

  it('gives OpenCode its model provider keys and box model logins only with the flag on', () => {
    expect(providerSupportOn('opencode', on)).toEqual(providerSupport('opencode'));
    const before = providerSupportOn('opencode', off);
    expect(before.loginKinds).toEqual(['api-key', 'auth-json']);
    expect(before.modelKey).toBeNull();
    expect(before.cloud?.loginKinds).toEqual(['api-key']);
    expect(before.cloud?.modelProviders).toEqual([]);
  });

  it('gives Claude Code its Bedrock login and box model logins only with the flag on', () => {
    expect(providerSupportOn('claude', on)).toEqual(providerSupport('claude'));
    const before = providerSupportOn('claude', off);
    expect(before.loginKinds).toEqual(['setup-token', 'api-key', 'vertex']);
    expect(before.cloud?.loginKinds).toEqual(['setup-token', 'api-key', 'vertex']);
    expect(before.cloud?.modelProviders).toEqual([]);
  });

  it('gives Antigravity its own Vertex AI login on a box whatever the flag, and the box’s and a Gemini API key only with it on', () => {
    expect(providerSupportOn('antigravity', on)).toEqual(providerSupport('antigravity'));
    const before = providerSupportOn('antigravity', off);
    expect(before.loginKinds).toEqual(['auth-json', 'vertex']);
    expect(before.cloud?.loginKinds).toEqual(['vertex']);
    expect(before.cloud?.modelProviders).toEqual([]);
  });
});

describe('providerSupportOnMachine', () => {
  it('gives Antigravity no Vertex AI login on a box whose controller does not say it runs one', () => {
    for (const antigravityVertex of [false, null, undefined]) {
      const support = providerSupportOnMachine({ antigravityVertex }, 'antigravity', on);
      expect(support.cloud?.loginKinds).toEqual([]);
      expect(support.cloud?.modelProviders).toEqual([]);
    }
  });

  it('gives it what the server offers on a box that does', () => {
    for (const flags of [on, off])
      expect(providerSupportOnMachine({ antigravityVertex: true }, 'antigravity', flags)).toEqual(
        providerSupportOn('antigravity', flags)
      );
  });
});
