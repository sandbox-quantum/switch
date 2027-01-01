import {
  cloudSupportOn,
  noProviderSupport,
  type ProviderSupport,
  supportWithFlag,
} from '@switch-console/chat-ui/model/provider-catalogue';
import type { FeatureFlagKey, FeatureFlags } from '@shared/core/feature-flags/feature-flags';

/**
 * A provider id: the id of a plugin in `packages/plugins/src/agents/impl/<id>/`.
 * Open rather than a union so that adding a provider changes no desktop code;
 * a value from storage is checked against the catalogue with
 * {@link isValidProviderId} or {@link asAgentProviderId}.
 */
export type AgentProviderId = string;

/**
 * What the desktop app shows and needs for one provider, built in the main
 * process from the provider's plugin metadata and its runtime entry in
 * `@switch-console/agent-providers`.
 */
export type AgentProviderDefinition = {
  id: AgentProviderId;
  name: string;
  /** Short one-liner shown in the agent info card. */
  description: string;
  docUrl: string;
  /** What to tell someone to install, where the product name alone would be ambiguous. */
  cliLabel: string;
  /** The bare product name, without the vendor `name` may carry: "Codex". */
  shortName: string;
  /**
   * The command a person runs on the execution machine to sign the CLI in.
   * Null where none is offered (Pi, whose own sign-in offers a Claude
   * subscription): it signs in only with a key, and no command is shown.
   */
  loginCommand: string | null;
  /**
   * Whether Console can run the sign-in itself with no terminal (its device
   * flow, or a sign-in command that prints a page and exits). False where
   * the sign-in is a terminal app, or there is none: Console offers the key
   * form instead, and says to run `loginCommand` in a terminal where there is one.
   */
  consoleSignIn: boolean;
  /** The Switch gateway's known-agent type, sent when an agent registers. */
  knownAgentType: string;
  /**
   * Whether it has an automatic review of its own for auto mode to turn on,
   * from its runtime. Auto mode is offered only where it does.
   */
  supportsAutoMode: boolean;
  /**
   * Whether a new agent on this provider starts in auto mode, where it has
   * one: false where nothing reviews an action before it runs in auto mode.
   * Read it through `newAgentPermissions`.
   */
  newAgentAutoMode: boolean;
  /**
   * Whether a new agent on this provider starts with bypass permissions on:
   * only Cursor, which has no auto mode. Read it through `newAgentPermissions`.
   */
  newAgentAutoApprove: boolean;
  /**
   * Whether a new agent on this provider placed on a Switch Cloud machine
   * starts with bypass permissions on: only Pi, which has no review of its
   * own. Read it through `newAgentPermissions`.
   */
  newAgentAutoApproveOnCloud: boolean;
  /**
   * What Switch can do for it beyond running it, from its runtime: the logins
   * a machine can be given, its browser sign-in, Switch Cloud and sending this
   * computer's sign-in. Read it through `providerSupport`.
   */
  support: ProviderSupport;
  supportsSubscriptionUsage: boolean;
};

type Catalogue = {
  providers: readonly AgentProviderDefinition[];
  byId: ReadonlyMap<string, AgentProviderDefinition>;
};

let catalogue: Catalogue | null = null;

/**
 * Install the provider catalogue. The main process builds it from the plugin
 * and runtime registries before anything else loads; the renderer fetches it
 * over RPC before its first render.
 */
export function setAgentProviderCatalogue(providers: readonly AgentProviderDefinition[]): void {
  const byId = new Map(providers.map((provider) => [provider.id, provider]));
  if (byId.size !== providers.length)
    throw new Error(
      `The agent provider catalogue names a provider twice: ${providers.map((p) => p.id).join(', ')}`
    );
  catalogue = { providers, byId };
}

function loaded(): Catalogue {
  if (!catalogue)
    throw new Error(
      'The agent provider catalogue was read before it was loaded. The main process sets it when its plugin registry loads, and the renderer before its first render.'
    );
  return catalogue;
}

/** Every provider, in the order the interface lists them. */
export function agentProviders(): readonly AgentProviderDefinition[] {
  return loaded().providers;
}

export function agentProviderIds(): AgentProviderId[] {
  return loaded().providers.map((provider) => provider.id);
}

/** Every provider's name as a sentence fragment: "Codex, Claude Code and OpenCode". */
export function providerNamesSentence(): string {
  const names = loaded().providers.map((provider) => provider.name);
  return names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names.at(-1)}` : names.join('');
}

/**
 * The providers a Switch server offers only with a feature flag on, each with
 * its flag; every other provider is always offered. The same as each entry's
 * `flag` in switch-core's `providers/registry.py`, which a core test holds
 * this to.
 */
export const PROVIDER_FLAGS: Readonly<Partial<Record<AgentProviderId, FeatureFlagKey>>> = {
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

/**
 * Whether a server with `flags` offers `id` for a new agent. An agent
 * already on a provider its server does not offer still runs; this decides
 * only what Console offers.
 */
export function providerOffered(id: AgentProviderId, flags: FeatureFlags): boolean {
  const flag = PROVIDER_FLAGS[id];
  return flag === undefined || flags[flag];
}

/** The providers a server with `flags` offers, in the order the interface lists them. */
export function offeredAgentProviders(flags: FeatureFlags): readonly AgentProviderDefinition[] {
  return agentProviders().filter((provider) => providerOffered(provider.id, flags));
}

export function getProvider(id: string): AgentProviderDefinition | undefined {
  return loaded().byId.get(id);
}

/**
 * What Switch can do for `id` beyond running it: none for an id this build
 * does not know, which an agent row or a machine's report from a newer
 * install can hold.
 */
export function providerSupport(id: string): ProviderSupport {
  return getProvider(id)?.support ?? noProviderSupport(id);
}

/**
 * What Switch can do for `id` on a server with `flags`: none for a provider
 * the server does not offer. A machine still reports such a provider, and its
 * row stays as it was before logins, browser sign-in and Switch Cloud were
 * offered for it: nothing to give it from here. An offered provider has the
 * logins only `additional_agent_providers` offers (Claude Code's Amazon
 * Bedrock key) only with that flag on (`supportWithFlag`).
 */
export function providerSupportOn(id: string, flags: FeatureFlags): ProviderSupport {
  return isValidProviderId(id) && !providerOffered(id, flags)
    ? noProviderSupport(id)
    : supportWithFlag(providerSupport(id), flags.additional_agent_providers);
}

/**
 * What Switch can do for `id` on `machine`: as on its server
 * (`providerSupportOn`), less what the machine's controller cannot run yet
 * (`cloudSupportOn`).
 */
export function providerSupportOnMachine(
  machine: { antigravityVertex?: boolean | null },
  id: string,
  flags: FeatureFlags
): ProviderSupport {
  return cloudSupportOn(providerSupportOn(id, flags), {
    antigravityVertex: machine.antigravityVertex,
  });
}

export function providerSupportsAutoMode(id: string): boolean {
  return getProvider(id)?.supportsAutoMode === true;
}

/** A registered provider's definition; throws for an id the catalogue does not have. */
export function requireProvider(id: string): AgentProviderDefinition {
  const provider = getProvider(id);
  if (!provider) throw new Error(`unknown agent provider '${id}'`);
  return provider;
}

export function isValidProviderId(value: unknown): value is AgentProviderId {
  return typeof value === 'string' && loaded().byId.has(value);
}

/**
 * Narrow a provider id that arrived as an opaque string — from a database row
 * or a launch spec read off disk — to a registered one.
 *
 * Throws rather than passing it through: every consumer dispatches on this
 * value, so an unregistered id silently selects no behaviour at all.
 */
export function asAgentProviderId(value: string): AgentProviderId {
  if (isValidProviderId(value)) return value;
  throw new Error(`unknown agent provider '${value}'`);
}

/**
 * Whether turning auto mode on for `id` lets commands run without anyone
 * reviewing them first: the providers with an auto mode a new agent does not
 * start in (OpenCode, Factory Droid). False for an id this build does not
 * know, which an agent row from a newer install can hold; the settings that
 * show this still render for it.
 */
export function autoModeIsUnreviewed(id: AgentProviderId): boolean {
  const provider = getProvider(id);
  return provider?.supportsAutoMode === true && !provider.newAgentAutoMode;
}

/**
 * What a provider is called in the interface — "Claude Code", not the `claude`
 * we key it by. An id this build does not know is returned as it stands: it
 * came from a real agent row, and showing it is more use than showing nothing.
 */
export function providerDisplayName(id: string | null | undefined): string | null {
  if (!id) return null;
  return getProvider(id)?.name ?? id;
}

/** What a provider is called, from the agent type the server records (`claude-code`). */
export function knownAgentTypeDisplayName(type: string | null | undefined): string | null {
  if (!type) return null;
  return (
    agentProviders().find((provider) => provider.knownAgentType === type)?.name ??
    providerDisplayName(type)
  );
}

export function getDescriptionForProvider(id: AgentProviderId): string | null {
  return getProvider(id)?.description ?? null;
}

export function getDocUrlForProvider(id: AgentProviderId): string | null {
  return getProvider(id)?.docUrl ?? null;
}
