import { LIST_PAGE_WIDTH } from '@switch-console/chat-ui/components/list-toolbar';
import { ServerPage, ServerTableEmpty } from '@switch-console/chat-ui/components/server-page';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Plus, TrendingUp, X } from 'lucide-react';
import { useState } from 'react';
import { formatAgentSkillUsage } from '@renderer/features/library/skill-usage-format';
import { skillsListKey } from '@renderer/features/library/skills-panel';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { isCloudMachine, type ManagedMachine } from '@shared/core/managed-agents/managed-agents';
import { serverSupportsSkillsRev18 } from '@shared/core/switch-servers/gateway-compatibility';

function outdatedControllerNotice(
  machine: ManagedMachine | null | undefined,
  hasAttached: boolean
): string {
  const lead = hasAttached
    ? "Attached skills aren't reaching this agent yet"
    : "Skills attached here won't reach this agent yet";
  const label = machine?.name ? ` on ${machine.name}` : '';
  if (machine && isCloudMachine(machine)) {
    return `${lead}: your cloud machine is still on an older version. It updates by itself, and skills will load from the agent's next message once it has. There's nothing you need to do.`;
  }
  if (machine?.kind === 'console') {
    return `${lead}: Switch Console${label} is too old to deliver them. Update Switch Console there, and they'll load from the agent's next message.`;
  }
  return `${lead}: the agent controller${label} is too old to deliver them. Update it, and they'll load from the agent's next message.`;
}

export const agentSkillsKey = (workspaceId: string, agentId: string) =>
  ['agent-skills', workspaceId, agentId] as const;

/**
 * Managed agent → Skills section (MVP): lists the Library skills attached to
 * this agent and lets the owner attach or detach their own skills. System
 * skills are intentionally omitted.
 */
export function AgentSkillsTab({
  serverId,
  workspaceId,
  agentId,
  agentName,
  machine,
  controllerSupportsSkills,
}: {
  serverId: string;
  workspaceId: string;
  agentId: string;
  agentName: string;
  machine?: ManagedMachine | null;
  controllerSupportsSkills?: boolean;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const [selectedSkillId, setSelectedSkillId] = useState('');
  const [error, setError] = useState<string | null>(null);

  const attached = useQuery({
    queryKey: agentSkillsKey(workspaceId, agentId),
    queryFn: () => rpc.workspaces.listAgentSkills({ workspaceId, agentId }),
  });

  const library = useQuery({
    queryKey: skillsListKey(workspaceId),
    queryFn: () => rpc.workspaces.listSkills({ workspaceId }),
  });

  const invalidate = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: agentSkillsKey(workspaceId, agentId) }),
      queryClient.invalidateQueries({ queryKey: skillsListKey(workspaceId) }),
      queryClient.invalidateQueries({ queryKey: ['library-skill', workspaceId] }),
    ]);
  };

  const attach = useMutation({
    mutationFn: (skillId: string) =>
      rpc.workspaces.attachAgentSkill({ workspaceId, agentId, skillId }),
    onSuccess: async () => {
      setError(null);
      setSelectedSkillId('');
      await invalidate();
    },
    onError: (err) => setError(failureText(err, 'Could not attach skill.')),
  });

  const detach = useMutation({
    mutationFn: (skillId: string) =>
      rpc.workspaces.detachAgentSkill({ workspaceId, agentId, skillId }),
    onSuccess: async () => {
      setError(null);
      await invalidate();
    },
    onError: (err) => setError(failureText(err, 'Could not detach skill.')),
  });

  const attachedList = attached.data ?? [];
  const attachedIds = new Set(attachedList.map((s) => s.id));
  const available = (library.data ?? []).filter((s) => !attachedIds.has(s.id));
  const usageSupported = serverSupportsSkillsRev18(
    switchServersStore.statusFor(serverId)?.user?.server
  );

  return (
    <ServerPage
      width={LIST_PAGE_WIDTH}
      title="Skills"
      description={`Skills attached to ${agentName}. Changes reach the agent from its next message.`}
    >
      <div className="flex flex-col gap-4">
        {error && (
          <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {error}
          </div>
        )}

        {machine != null && controllerSupportsSkills === false ? (
          <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-900 dark:text-amber-200">
            {outdatedControllerNotice(machine, attachedList.length > 0)}
          </div>
        ) : (
          attachedList.length > 0 &&
          machine?.state === 'offline' && (
            <div className="bg-muted/40 text-muted-foreground rounded-md border border-border px-3 py-2 text-sm">
              Waiting for {machine.name || "this agent's machine"} to come online. Attached skills
              will load from the agent&apos;s next message once it reconnects.
            </div>
          )
        )}

        <div className="bg-card flex flex-wrap items-center gap-2 rounded-lg border border-border p-3">
          {library.isError ? (
            <div className="flex w-full items-center justify-between gap-3 text-xs text-destructive">
              <span>{failureText(library.error, 'Could not load your Library skills.')}</span>
              <Button variant="outline" size="sm" onClick={() => void library.refetch()}>
                Try again
              </Button>
            </div>
          ) : library.isLoading ? (
            <span className="text-muted-foreground text-xs">Loading your Library skills…</span>
          ) : available.length > 0 ? (
            <>
              <select
                value={selectedSkillId}
                onChange={(e) => setSelectedSkillId(e.target.value)}
                className="border-input min-w-[220px] flex-1 rounded-md border bg-background px-3 py-1.5 text-sm text-foreground"
              >
                <option value="">Choose a skill from your Library…</option>
                {available.map((skill) => (
                  <option key={skill.id} value={skill.id}>
                    {skill.title} ({skill.slug})
                  </option>
                ))}
              </select>
              <Button
                size="sm"
                disabled={!selectedSkillId || attach.isPending}
                onClick={() => selectedSkillId && attach.mutate(selectedSkillId)}
              >
                <Plus className="size-4" />
                {attach.isPending ? 'Attaching…' : 'Attach skill'}
              </Button>
            </>
          ) : (
            <div className="text-muted-foreground flex w-full items-center justify-between gap-3 text-xs">
              <span>
                {(library.data ?? []).length === 0
                  ? 'You have no skills in your Library yet.'
                  : 'All of your Library skills are already attached to this agent.'}
              </span>
              <Button
                variant="outline"
                size="sm"
                onClick={() => navigate('library', { serverId, kind: 'skills' })}
              >
                Open Resources → Skills
              </Button>
            </div>
          )}
        </div>

        {attached.isError ? (
          <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {failureText(attached.error, 'Could not load attached skills.')}
          </div>
        ) : attached.isLoading ? (
          <div className="text-muted-foreground py-8 text-center text-sm">Loading skills…</div>
        ) : attachedList.length === 0 ? (
          <ServerTableEmpty>
            No skills attached yet. Attach a skill from your Library above so this agent can load it
            on demand.
          </ServerTableEmpty>
        ) : (
          <div className="bg-card divide-y divide-border overflow-hidden rounded-lg border border-border">
            {attachedList.map((skill) => (
              <div
                key={skill.id}
                className="hover:bg-muted/40 relative flex items-start justify-between gap-4 px-4 py-3 transition-colors"
              >
                <button
                  type="button"
                  aria-label={`Open ${skill.title}`}
                  onClick={() =>
                    navigate('library', { serverId, kind: 'skills', skillId: skill.id })
                  }
                  className="focus-visible:ring-ring absolute inset-0 cursor-pointer rounded-none focus-visible:ring-2 focus-visible:outline-none focus-visible:ring-inset"
                />
                <div className="pointer-events-none relative min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-medium text-foreground">{skill.title}</span>
                    <span className="text-muted-foreground font-mono text-xs">{skill.slug}</span>
                  </div>
                  {skill.description && (
                    <p className="text-muted-foreground mt-0.5 text-xs">{skill.description}</p>
                  )}
                  {usageSupported &&
                    (skill.usageTracked === false || typeof skill.usage30dCount === 'number') &&
                    (() => {
                      const usage = formatAgentSkillUsage(
                        skill.usage30dCount ?? 0,
                        skill.lastUsedAt,
                        skill.attachedAt,
                        skill.createdAt,
                        agentName,
                        undefined,
                        skill.usageCountedSince,
                        skill.usageTracked
                      );
                      return (
                        <p
                          className={`mt-1 flex items-center gap-1 text-xs ${
                            usage.tone === 'amber'
                              ? 'text-amber-700 dark:text-amber-400'
                              : 'text-muted-foreground'
                          }`}
                        >
                          <TrendingUp className="size-3 shrink-0" />
                          <span>{usage.text}</span>
                        </p>
                      );
                    })()}
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  className="relative z-10 shrink-0"
                  disabled={detach.isPending}
                  onClick={() => detach.mutate(skill.id)}
                  title="Detach skill"
                >
                  <X className="size-4" />
                  Detach
                </Button>
              </div>
            ))}
          </div>
        )}
      </div>
    </ServerPage>
  );
}
