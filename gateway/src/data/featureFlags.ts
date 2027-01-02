import type { FeatureFlagState } from "@switch-console/switch-client/contracts/account";
import { accountClient } from "./clients";

/** The deployment's feature flags the dashboard acts on. The server sends
 * every flag it knows (`GET /gateway/feature-flags`); the dashboard keeps its
 * own list, and a key it does not know, or one the server did not send, is
 * off. Flags are set when the server is deployed, so they are read once per
 * page load. */

export const AGENT_MANAGEMENT = "agent_management";
export const HOSTED_AGENTS = "hosted_agents";
/** The server is Switch Cloud, rather than one someone hosts themselves. */
export const SWITCH_CLOUD = "switch_cloud";
/** The experimental agent providers (DeepSeek Harness, Pi, GitHub Copilot…):
 *  the served providers list already leaves them out without it; this is for
 *  what the dashboard shows of a provider a device reports. */
export const ADDITIONAL_AGENT_PROVIDERS = "additional_agent_providers";
/** People add their own remote MCP servers as connectors. */
export const CUSTOM_CONNECTORS = "custom_connectors";
/** The skills Library and attaching skills to agents. */
export const SKILLS = "skills";
/** People give their own agents secrets, sealed to the machine that runs each. */
export const AGENT_SECRETS = "agent_secrets";
/** Apps (plug-ins) a workspace installs on top of Switch (the Apps page). */
export const PLUGINS = "plugins";
/** The server was installed in the customer's own cloud with the self-deploy
 *  package, which always turns this on: Organization settings › Cluster exists
 *  only there. Nothing else sets it, so Switch Cloud and other servers never
 *  show the page. */
export const PRIVATE_CLUSTER = "private_cluster";

const KNOWN = [
  AGENT_MANAGEMENT,
  HOSTED_AGENTS,
  SWITCH_CLOUD,
  ADDITIONAL_AGENT_PROVIDERS,
  CUSTOM_CONNECTORS,
  SKILLS,
  AGENT_SECRETS,
  PLUGINS,
  PRIVATE_CLUSTER,
] as const;

export type FeatureFlagKey = (typeof KNOWN)[number];

export type FeatureFlags = Readonly<Record<FeatureFlagKey, boolean>>;


export const ALL_OFF: FeatureFlags = Object.fromEntries(
  KNOWN.map((key) => [key, false]),
) as Record<FeatureFlagKey, boolean>;

export function featureFlagsFrom(states: FeatureFlagState[]): FeatureFlags {
  const sent = new Map(states.map((s) => [s.key, s.enabled]));
  return Object.fromEntries(
    KNOWN.map((key) => [key, sent.get(key) === true]),
  ) as Record<FeatureFlagKey, boolean>;
}

/** What an operator adds to the deployment to turn `key` on. */
export function howToTurnOn(key: FeatureFlagKey): string {
  return `An operator turns it on by adding ${key} to FEATURE_FLAGS_ENABLED.`;
}

/** The deployment's flags the dashboard acts on, read from the server. */
export async function fetchFeatureFlags(): Promise<FeatureFlags> {
  return featureFlagsFrom(await accountClient.featureFlags());
}
