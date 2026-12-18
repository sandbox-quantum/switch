import type { SkillAttachPlaceKind } from "@switch-console/chat-ui/model/skill-attach-picker";
import type { SkillPanelAgent } from "@switch-console/chat-ui/model/skill-page";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import type { SkillAttachedAgent } from "../../data/api";
import {
  type ManagedAgent,
  fetchManagedAgents,
  fetchProviders,
  providerLabel,
} from "../../data/management";
import { PROVIDERS_KEY } from "../ai-providers/DeviceProviders";

function placeKindFor(agent: ManagedAgent | undefined): SkillAttachPlaceKind {
  if (agent?.controller_kind === "ec2") return "cloud";
  if (agent?.controller_kind === "console") return "console";
  return "controller";
}

/**
 * Enrich a skill's `attached_agents` list with avatar, provider, and device
 * details from `/management/agents` when any agent is attached. Falls back
 * cleanly if managed agents or providers are unavailable.
 */
export function useSkillPanelAgents(attached: readonly SkillAttachedAgent[]): SkillPanelAgent[] {
  const [managed, setManaged] = useState<ManagedAgent[]>([]);
  const hasAny = attached.length > 0;
  const providersQuery = useQuery({
    queryKey: [...PROVIDERS_KEY, "catalogue"],
    queryFn: fetchProviders,
    staleTime: 5 * 60_000,
    enabled: hasAny,
  });
  const providers = providersQuery.data ?? [];

  useEffect(() => {
    if (!hasAny) return;
    let active = true;
    void fetchManagedAgents()
      .then((list) => {
        if (active) setManaged(list);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [hasAny]);

  return useMemo(() => {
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
}
