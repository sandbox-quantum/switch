import type { AgentProviderConfig } from '@shared/core/agents/agent-provider-config';
import {
  requireProvider,
  type AgentProviderId,
} from '@shared/core/providers/agent-provider-registry';

/**
 * A Switch agent: an agent identity bound to a single provider, living at a
 * location (a working directory on this machine or an SSH host). Many agents
 * may share a location. `switchAgentId` / `apiEndpoint` carry the Switch
 * identity detected from the location dir's `.claude/settings.local.json`.
 * `workspaceId` is the workspace the agent belongs to; null means unlinked —
 * the workspace it was in is no longer registered in this app.
 */
export type Agent = {
  id: string;
  locationId: string;
  /** The agent's single identity. For a provider that launches as a named
   * definition (Claude Code → `--agent <name>`) this is that name; turning the
   * name into a launch is the provider's business (CHOO-1440). */
  name: string;
  providerId: AgentProviderId;
  switchAgentId: string | null;
  apiEndpoint: string | null;
  workspaceId: string | null;
  /**
   * The server hosting `workspaceId`, denormalised onto the agent: null exactly
   * when `workspaceId` is. Reaching an agent's gateway means reaching its
   * workspace's server, and this saves every caller repeating that one hop.
   */
  serverId: string | null;
  status: string | null;
  /** When true, Switch Console launches this agent's CLI with its auto-approve /
   * "bypass permissions" flag, skipping every permission check. Wins over
   * `autoMode`. New-agent defaults depend on the provider. */
  autoApprove: boolean;
  /** When true, sessions run in the provider's own auto mode: safe actions run
   * without asking, risky ones still ask. Available only when the provider
   * supports automatic review; editable per agent. */
  autoMode: boolean;
  /** The agent's owner on the Switch server, set when the agent was loaded from
   * another install. Null for agents this Console created. */
  ownerName: string | null;
  /** Per-agent, provider-specific launch config (e.g. Codex model / effort /
   * instructions). Null when unset. */
  providerConfig: AgentProviderConfig | null;
  createdAt: string;
  updatedAt: string;
};

export type CreateAgentParams = {
  id: string;
  locationId: string;
  name: string;
  providerId: AgentProviderId;
  switchAgentId: string | null;
  apiEndpoint: string | null;
  /** The workspace this agent belongs to. Every agent must have one — it is
   * chosen and verified at onboarding (legacy rows may still be null until the
   * user assigns one). */
  workspaceId: string;
  /** Seed for the per-agent bypass-permissions flag. */
  autoApprove: boolean;
  /** Seed for the per-agent auto mode flag. */
  autoMode: boolean;
  /** The agent's owner on the Switch server, when loaded from another install. */
  ownerName?: string | null;
  /** Optional per-agent provider config set at creation. */
  providerConfig?: AgentProviderConfig | null;
};

/**
 * The permission settings a new agent on `providerId` starts with, on a
 * Switch Cloud machine when `cloud`. Auto mode is on where it is the
 * provider's own review, and off where nothing would review an action in it
 * (OpenCode, Factory Droid) or the provider has no auto mode
 * (`supportsAutoMode`): the agent asks its owner instead. Bypass is off but
 * on Cursor (`newAgentAutoApprove`), which has no auto mode, and on Pi on a
 * Switch Cloud machine (`newAgentAutoApproveOnCloud`), which has no review
 * either. All of them come from the provider's runtime in
 * `@switch-console/agent-providers`.
 */
export function newAgentPermissions(
  providerId: AgentProviderId,
  { cloud = false }: { cloud?: boolean } = {}
): {
  autoApprove: boolean;
  autoMode: boolean;
} {
  const provider = requireProvider(providerId);
  return {
    autoApprove: provider.newAgentAutoApprove || (cloud && provider.newAgentAutoApproveOnCloud),
    autoMode: provider.supportsAutoMode && provider.newAgentAutoMode,
  };
}
