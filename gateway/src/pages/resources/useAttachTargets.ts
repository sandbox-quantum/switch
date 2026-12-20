import { useEffect, useState } from "react";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { formatSkillApiError } from "./skillFiles";
import { attachBlock } from "./skillSharing";
import { useSkillLimits } from "./useSkillLimits";

export const managedAgentLabel = (agent: ManagedAgent) => agent.display_name || agent.name;

export interface AttachTargetRow {
  agent: ManagedAgent;
  label: string;
  isPending: boolean;
  block: ReturnType<typeof attachBlock>;
}

/**
 * Row-state loader for the web "Attach to agent…" dialog: eligible-agent
 * filter, sort order, and block rules.
 */
export function useAttachTargets(skill: Pick<SkillSummary, "id" | "slug">) {
  const limits = useSkillLimits(true);
  const [agents, setAgents] = useState<ManagedAgent[] | null>(null);
  const [attachedTo, setAttachedTo] = useState<Readonly<Record<string, SkillSummary[]>>>({});
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    setAgents(null);
    setAttachedTo({});
    setLoadError(null);
    void (async () => {
      try {
        const mine = (await managementClient.managedAgents())
          .filter((agent) => agent.can_edit !== false)
          .sort((a, b) => managedAgentLabel(a).localeCompare(managedAgentLabel(b)));
        if (!current) return;
        setAgents(mine);
        await Promise.all(
          mine.map(async (agent) => {
            // An agent whose skills can't be read is still offered: attaching
            // is refused where it can't be done, with the reason.
            const has = await skillsClient.agentSkills(agent.agent_id).catch(() => []);
            if (current) setAttachedTo((prev) => ({ ...prev, [agent.agent_id]: has }));
          }),
        );
      } catch (err) {
        if (current) setLoadError(formatSkillApiError(err, "Could not read your agents."));
      }
    })();
    return () => {
      current = false;
    };
  }, [skill.id]);

  const rows: AttachTargetRow[] = (agents ?? []).map((agent) => {
    const has = attachedTo[agent.agent_id];
    const block = attachBlock({
      skill,
      attached: has ?? [],
      maxSkillsPerAgent: limits.maxSkillsPerAgent,
    });
    return {
      agent,
      label: managedAgentLabel(agent),
      isPending: has === undefined,
      block,
    };
  });

  return {
    agents,
    rows,
    loadError,
    isPending: agents === null && loadError === null,
  };
}
