import type { SkillAttachPlaceKind } from "@switch-console/chat-ui/model/skill-attach-picker";
import type { SkillPanelAgent } from "@switch-console/chat-ui/model/skill-page";
import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import type { ManagedAgent, ProviderInfo } from "@switch-console/switch-client/contracts/management";
import type { SkillAttachedAgent } from "@switch-console/switch-client/contracts/skills";
import { managementClient } from "../../data/clients";
import { providerLabel } from "../../data/management";
import { PROVIDERS_KEY } from "../ai-providers/DeviceProviders";

const EMPTY_MANAGED: ManagedAgent[] = [];
const EMPTY_PROVIDERS: ProviderInfo[] = [];

function placeKindFor(agent: ManagedAgent | undefined): SkillAttachPlaceKind {
  if (!agent) return "unknown";
  if (agent.controller_kind === "ec2") return "cloud";
  if (agent.controller_kind === "console") return "console";
  return "controller";
}

/**
 * Enrich a skill's `attached_agents` list with avatar, provider, and device
 * details from `/management/agents` when any agent is attached. Surfaces an
 * error note if managed agents couldn't be loaded rather than silently
 * omitting device details.
 */
export function useSkillPanelAgents(attached: readonly SkillAttachedAgent[]): {
  agents: SkillPanelAgent[];
  detailsError: string | null;
} {
  const hasAny = attached.length > 0;
  const managedQuery = useQuery({
    queryKey: [...PROVIDERS_KEY, "managed-agents"],
    queryFn: () => managementClient.managedAgents(),
    enabled: hasAny,
  });
  const providersQuery = useQuery({
    queryKey: [...PROVIDERS_KEY, "catalogue"],
    queryFn: () => managementClient.providers(),
    staleTime: 5 * 60_000,
    enabled: hasAny,
  });
  const managed = managedQuery.data ?? EMPTY_MANAGED;
  const providers = providersQuery.data ?? EMPTY_PROVIDERS;

  const agents = useMemo(() => {
    const byId = new Map(managed.map((agent) => [agent.agent_id, agent]));
    return attached.map((each) => {
      const view = byId.get(each.id);
      const oldController =
        each.controller_supports_skills === false || view?.controller_supports_skills === false;
      const providerId = view?.definition?.provider;
      return {
        id: each.id,
        name: each.display_name || each.name,
        iconUrl: view?.icon_url ?? null,
        provider: providerId ? providerLabel(providers, providerId) : "",
        placeName: view?.controller_name ?? null,
        placeKind: placeKindFor(view),
        oldController,
      };
    });
  }, [attached, managed, providers]);

  return {
    agents,
    detailsError: hasAny && managedQuery.isError ? "Could not load device details." : null,
  };
}
