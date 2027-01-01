import { describe, expect, it, vi } from 'vitest';

/** A fresh copy of the module, with no catalogue installed yet. */
async function freshRegistry() {
  vi.resetModules();
  return import('./agent-provider-registry');
}

const provider = (id: string, name: string) => ({
  id,
  name,
  description: `${name} description`,
  docUrl: `https://${id}.example.com`,
  cliLabel: name,
  shortName: name,
  loginCommand: `${id} login`,
  consoleSignIn: true,
  knownAgentType: id,
  supportsAutoMode: true,
  newAgentAutoMode: true,
  newAgentAutoApprove: false,
  newAgentAutoApproveOnCloud: false,
  support: {
    id,
    loginKinds: [],
    localSignIn: false,
    modelKey: null,
    browserSignIn: null,
    cloud: null,
  },
  supportsSubscriptionUsage: false,
});

describe('agent provider catalogue', () => {
  it('refuses to answer before it is loaded', async () => {
    const registry = await freshRegistry();

    expect(() => registry.agentProviders()).toThrow('read before it was loaded');
    expect(() => registry.isValidProviderId('claude')).toThrow('read before it was loaded');
    expect(() => registry.providerDisplayName('claude')).toThrow('read before it was loaded');
  });

  it('answers from the providers it was given, in their order', async () => {
    const registry = await freshRegistry();
    registry.setAgentProviderCatalogue([provider('b', 'Bee'), provider('a', 'Ay')]);

    expect(registry.agentProviderIds()).toEqual(['b', 'a']);
    expect(registry.providerNamesSentence()).toBe('Bee and Ay');
    expect(registry.asAgentProviderId('a')).toBe('a');
    expect(() => registry.asAgentProviderId('c')).toThrow("unknown agent provider 'c'");
    expect(registry.providerDisplayName('c')).toBe('c');
  });

  it('refuses a catalogue that names a provider twice', async () => {
    const registry = await freshRegistry();

    expect(() =>
      registry.setAgentProviderCatalogue([provider('a', 'Ay'), provider('a', 'Ay again')])
    ).toThrow('names a provider twice');
  });
});

describe('the providers a server offers', () => {
  it('leaves out a flagged provider until its flag is on', async () => {
    const { allFeatureFlagsOff } = await import('@shared/core/feature-flags/feature-flags');
    const registry = await freshRegistry();
    registry.setAgentProviderCatalogue([
      provider('claude', 'Claude Code'),
      provider('goose', 'Goose'),
      provider('junie', 'Junie'),
    ]);
    const off = allFeatureFlagsOff();
    const on = { ...off, additional_agent_providers: true };

    expect(registry.offeredAgentProviders(off).map((p) => p.id)).toEqual(['claude']);
    expect(registry.offeredAgentProviders(on).map((p) => p.id)).toEqual([
      'claude',
      'goose',
      'junie',
    ]);
    expect(registry.providerOffered('goose', off)).toBe(false);
    expect(registry.providerOffered('claude', off)).toBe(true);
  });
});
