import { PROVIDER_RUNTIMES, providerRuntimeIds } from '@switch-console/agent-providers';
import { pluginRegistry } from '@switch-console/plugins/agents';

/**
 * The providers both halves of a registration name: a plugin, and a runtime
 * the execution host can run. A provider with only one half is a build that
 * would report it and then fail to run it, so that refuses to start instead.
 */
export function registeredProviders(
  plugins: readonly string[],
  runtimes: readonly string[]
): readonly string[] {
  const missingRuntime = plugins.filter((id) => !runtimes.includes(id));
  const missingPlugin = runtimes.filter((id) => !plugins.includes(id));
  if (missingRuntime.length || missingPlugin.length)
    throw new Error(
      [
        'Agent provider registration is incomplete.',
        ...(missingRuntime.length
          ? [`No runtime in agent-providers for: ${missingRuntime.join(', ')}.`]
          : []),
        ...(missingPlugin.length ? [`No plugin for: ${missingPlugin.join(', ')}.`] : []),
      ].join(' ')
    );
  return plugins;
}

export const PROVIDERS: readonly string[] = registeredProviders(
  pluginRegistry.ids(),
  providerRuntimeIds()
);

/**
 * The providers a box offers: those its image carries the CLIs for, or may
 * (a runtime's `box`). Every other provider stays registered, for desktop and
 * self-installed machines; a box neither reports it nor runs an agent that
 * names it.
 */
export const BOX_PROVIDERS: readonly string[] = PROVIDER_RUNTIMES.filter(
  (runtime) => runtime.box !== null
).map((runtime) => runtime.id);

/**
 * The providers this controller offers: every registered one, or in box mode
 * only `BOX_PROVIDERS`. A box provider that isn't registered refuses, so the
 * list can't name a provider this build has dropped.
 */
export function providersFor(
  box: boolean,
  registered: readonly string[] = PROVIDERS,
  boxProviders: readonly string[] = BOX_PROVIDERS
): readonly string[] {
  if (!box) return registered;
  const missing = boxProviders.filter((id) => !registered.includes(id));
  if (missing.length) throw new Error(`Box providers with no registration: ${missing.join(', ')}.`);
  return registered.filter((id) => boxProviders.includes(id));
}

/**
 * The providers a Switch server offers only with a feature flag on, each with
 * its flag; every other provider every server offers. The same as each
 * entry's `flag` in switch-core's `providers/registry.py`, which a core test
 * holds this to.
 */
export const PROVIDER_FLAGS: Readonly<Record<string, string>> = {
  'deepseek-harness': 'additional_agent_providers',
  pi: 'additional_agent_providers',
  copilot: 'additional_agent_providers',
  kiro: 'additional_agent_providers',
  'mistral-vibe': 'additional_agent_providers',
  goose: 'additional_agent_providers',
  qwen: 'additional_agent_providers',
  droid: 'additional_agent_providers',
  cline: 'additional_agent_providers',
  junie: 'additional_agent_providers',
  hermes: 'additional_agent_providers',
  muse: 'additional_agent_providers',
};

/** The flag that offers the experimental providers, and on a box their model providers and box model logins. */
export const ADDITIONAL_AGENT_PROVIDERS_FLAG = 'additional_agent_providers';

/**
 * Whether the server offers what `additional_agent_providers` adds, as its
 * last status answer said: the flag in its `feature_flags`, or, from a server
 * that doesn't send that flag there, any provider the flag offers among its
 * `offered_providers`. Null answers (none yet): not offered.
 */
export function additionalProvidersOffered(
  flags: unknown,
  serverOffers: readonly string[] | null
): boolean {
  if (typeof flags === 'object' && flags !== null) {
    const value = (flags as Record<string, unknown>)[ADDITIONAL_AGENT_PROVIDERS_FLAG];
    if (typeof value === 'boolean') return value;
  }
  return (serverOffers ?? []).some((id) => PROVIDER_FLAGS[id] === ADDITIONAL_AGENT_PROVIDERS_FLAG);
}

/**
 * What a box offers of `providers` (`providersFor(true)`): a provider every
 * server offers, and a flagged one (`PROVIDER_FLAGS`) only once the server
 * names it among those its flags offer (`offered_providers` in its status
 * answer). Null, as until the server has said or from a server that predates
 * saying: none of the flagged ones. So with the flag off a box neither checks,
 * reports nor runs a flagged provider, though its image carries the CLI.
 */
export function offeredOnBox(
  providers: readonly string[],
  serverOffers: readonly string[] | null
): readonly string[] {
  return providers.filter(
    (id) => PROVIDER_FLAGS[id] === undefined || (serverOffers?.includes(id) ?? false)
  );
}
