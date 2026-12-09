import registered from '../../../agent-providers/src/providers/support.json';
import {
  type ProviderSupport,
  providerSupportFromServer,
  type ServedProviderSupport,
} from './provider-catalogue';

/**
 * Each provider's support as switch-core serves it and Console's runtime
 * registry holds it (`support.json`, which a test on each side holds its own
 * registry to), for tests of what the apps make of it.
 */
export const REGISTERED_SUPPORT: readonly ProviderSupport[] = Object.entries(registered).map(
  ([id, served]) => providerSupportFromServer({ id, ...served } as ServedProviderSupport)
);

/** The registered support of `id`; throws for a provider neither registry has. */
export function registeredSupport(id: string): ProviderSupport {
  const support = REGISTERED_SUPPORT.find((each) => each.id === id);
  if (!support) throw new Error(`No provider ${id} in support.json`);
  return support;
}
