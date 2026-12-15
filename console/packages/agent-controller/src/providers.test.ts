import { providerRuntimeIds } from '@switch-console/agent-providers';
import { pluginRegistry } from '@switch-console/plugins/agents';
import { describe, expect, it } from 'vitest';
import {
  additionalProvidersOffered,
  BOX_PROVIDERS,
  offeredOnBox,
  PROVIDER_FLAGS,
  PROVIDERS,
  providersFor,
  registeredProviders,
} from './providers';

it('runs every provider that has both a plugin and a runtime', () => {
  expect([...PROVIDERS].sort()).toEqual([...pluginRegistry.ids()].sort());
  expect([...PROVIDERS].sort()).toEqual([...providerRuntimeIds()].sort());
});

it('refuses a provider registered on only one side, naming the missing half', () => {
  expect(() => registeredProviders(['claude', 'newcli'], ['claude'])).toThrow(
    'No runtime in agent-providers for: newcli.'
  );
  expect(() => registeredProviders(['claude'], ['claude', 'newcli'])).toThrow(
    'No plugin for: newcli.'
  );
});

it('offers every registered provider outside box mode', () => {
  expect(providersFor(false)).toEqual(PROVIDERS);
});

it('offers only the box providers in box mode, every one of them registered', () => {
  const offered = providersFor(true);
  expect([...offered].sort()).toEqual([...BOX_PROVIDERS].sort());
  expect(PROVIDERS.filter((id) => !offered.includes(id)).length).toBeGreaterThan(0);
});

it('refuses a box provider this build has no registration for', () => {
  expect(() => providersFor(true, ['claude'], ['claude', 'gone'])).toThrow(
    'Box providers with no registration: gone.'
  );
});

const GA = ['claude', 'codex', 'opencode', 'cursor', 'antigravity'];

it('offers no flagged provider on a box until its server names it, as before them', () => {
  const box = providersFor(true);
  // Until the server says, or from one that predates saying: the GA five, as main's box offered.
  expect([...offeredOnBox(box, null)].sort()).toEqual([...GA].sort());
  // A server with `additional_agent_providers` off names only those.
  expect([...offeredOnBox(box, GA)].sort()).toEqual([...GA].sort());
  // With it on, every box provider, flagged ones included.
  expect([...offeredOnBox(box, PROVIDERS)].sort()).toEqual([...BOX_PROVIDERS].sort());
  expect(BOX_PROVIDERS.filter((id) => PROVIDER_FLAGS[id] !== undefined).length).toBeGreaterThan(0);
  // A provider every server offers is offered even by a server that leaves it out.
  expect(offeredOnBox(['claude', 'copilot'], [])).toEqual(['claude']);
});

it('names a flag for every registered provider but the GA five', () => {
  expect(PROVIDERS.filter((id) => PROVIDER_FLAGS[id] === undefined).sort()).toEqual([...GA].sort());
  for (const id of Object.keys(PROVIDER_FLAGS)) expect(PROVIDERS).toContain(id);
});

describe('what additional_agent_providers offers on a box', () => {
  it('follows the flag the server sends, and else the providers it offers', () => {
    expect(additionalProvidersOffered({ additional_agent_providers: true }, null)).toBe(true);
    expect(additionalProvidersOffered({ additional_agent_providers: false }, ['goose'])).toBe(
      false
    );
    expect(additionalProvidersOffered({}, ['claude', 'goose'])).toBe(true);
    expect(additionalProvidersOffered(undefined, ['claude', 'codex'])).toBe(false);
    expect(additionalProvidersOffered(undefined, null)).toBe(false);
  });
});
