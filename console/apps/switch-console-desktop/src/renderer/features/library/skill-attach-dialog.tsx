import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Checkbox } from '@switch-console/chat-ui/primitives/checkbox';
import {
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { Plus } from 'lucide-react';
import { useState } from 'react';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { type BaseModalProps, useShowModal } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import { ModalLayout } from '@renderer/lib/ui/modal-layout';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';
import { agentSkillsKey, invalidateSkills, isSkillNotFound } from './skill-queries';
import {
  agentsText,
  attachBlock,
  attachSuccessToast,
  outdatedControllerAttachWarning,
  ownerAndUpdated,
  stoppedSharingText,
} from './skill-sharing-model';

/** `gone`: the skill stopped being shared (or was deleted) while the dialog was open. */
export type AttachSkillResult = 'attached' | 'gone';

type Props = BaseModalProps<AttachSkillResult> & {
  serverId: string;
  workspaceId: string;
  skill: Pick<
    LibrarySkillSummary,
    | 'id'
    | 'slug'
    | 'title'
    | 'canEdit'
    | 'ownerName'
    | 'ownerInWorkspace'
    | 'updatedAt'
    | 'hasScripts'
  >;
};

/**
 * Attach a skill someone shares to several of the caller's agents at once. An
 * agent that can't take it is listed with the reason rather than left out, so
 * nobody wonders where it went.
 */
export function AttachSkillModal({ serverId, workspaceId, skill, onSuccess, onClose }: Props) {
  const queryClient = useQueryClient();
  const showAddAgentModal = useShowModal('addAgentModal');
  const managed = useManagedAgents(serverId);
  const agents = (managed.data ?? [])
    .filter((agent) => agent.workspaceId === workspaceId && agent.canEdit !== false)
    .sort((a, b) => managedAgentLabel(a).localeCompare(managedAgentLabel(b)));
  const limits = useQuery({
    queryKey: ['skill-limits', workspaceId],
    queryFn: () => rpc.workspaces.getSkillLimits({ workspaceId }),
    staleTime: 60_000,
    retry: false,
  });
  const attachedTo = useQueries({
    queries: agents.map((agent) => ({
      queryKey: agentSkillsKey(workspaceId, agent.agentId),
      queryFn: () => rpc.workspaces.listAgentSkills({ workspaceId, agentId: agent.agentId }),
    })),
  });
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  // What each attempt came to: true once attached here, else why it failed.
  const [outcome, setOutcome] = useState<Readonly<Record<string, true | string>>>({});
  const [busy, setBusy] = useState(false);
  // The agents that got the skill before it stopped being shared (or was deleted).
  const [goneAfter, setGoneAfter] = useState<readonly string[] | null>(null);
  // Only "Done" closes it then, so the page behind always learns the skill is gone.
  useCloseGuard(busy || goneAfter !== null);
  const attachedAny = Object.values(outcome).some((each) => each === true);
  const failedAny = Object.values(outcome).some((each) => each !== true);

  const rows = agents.map((agent, index) => {
    const has = attachedTo[index];
    const result = outcome[agent.agentId];
    const block =
      result === true
        ? { kind: 'attached' as const, text: 'attached' }
        : attachBlock({
            skill,
            attached: has?.data ?? [],
            maxSkillsPerAgent: limits.data?.maxSkillsPerAgent ?? null,
          });
    const warning =
      block === null && agent.controllerSupportsSkills === false
        ? outdatedControllerAttachWarning(agent.machine)
        : null;
    return { agent, has, result, block, warning };
  });

  const allAlreadyAttached =
    rows.length > 0 &&
    !attachedAny &&
    !failedAny &&
    rows.every((row) => row.has?.isPending !== true && row.block?.kind === 'attached');

  const toggle = (agentId: string, on: boolean) => {
    const next = new Set(chosen);
    if (on) next.add(agentId);
    else next.delete(agentId);
    setChosen(next);
  };

  const attach = async () => {
    setBusy(true);
    const next: Record<string, true | string> = { ...outcome };
    const newlyAttachedIds: string[] = [];
    let gone = false;
    for (const agentId of chosen) {
      try {
        await rpc.workspaces.attachAgentSkill({ workspaceId, agentId, skillId: skill.id });
        next[agentId] = true;
        newlyAttachedIds.push(agentId);
      } catch (err) {
        if (isSkillNotFound(err)) {
          gone = true;
          break;
        }
        next[agentId] = failureText(err, 'Could not attach the skill.');
      }
    }
    await invalidateSkills(queryClient, workspaceId);
    if (gone) {
      if (skill.canEdit) {
        toast({ title: 'This skill was deleted.' });
        onSuccess('gone');
        return;
      }
      const got = agents.filter((agent) => next[agent.agentId] === true).map(managedAgentLabel);
      if (got.length === 0) {
        onSuccess('gone');
        return;
      }
      // Those agents hold a copy now; say which rather than drop them silently.
      setGoneAfter(got);
      setBusy(false);
      return;
    }
    if (Object.values(next).every((each) => each === true)) {
      const attachedAgents = agents
        .filter((agent) => newlyAttachedIds.includes(agent.agentId))
        .map((agent) => ({
          label: managedAgentLabel(agent),
          controllerSupportsSkills: agent.controllerSupportsSkills,
          machine: agent.machine,
        }));
      if (attachedAgents.length > 0) {
        toast(attachSuccessToast(attachedAgents));
      }
      onSuccess('attached');
      return;
    }
    // The ones that failed stay listed with why; ticking one again retries it.
    setOutcome(next);
    setChosen(new Set());
    setBusy(false);
  };

  const now = new Date();
  return (
    <ModalLayout
      header={
        <DialogHeader
          showCloseButton={!busy && goneAfter === null}
          className="flex-col items-start gap-1 text-left"
        >
          <DialogTitle>Attach &quot;{skill.title}&quot;</DialogTitle>
          <DialogDescription>
            {skill.canEdit ? (
              <>
                Yours
                {skill.hasScripts && (
                  <>
                    {' · '}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
                . Changes you save reach these agents automatically.
              </>
            ) : (
              <>
                By {ownerAndUpdated(skill, now)}
                {skill.hasScripts && (
                  <>
                    {' · '}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
                . Updates reach these agents automatically.
              </>
            )}
          </DialogDescription>
        </DialogHeader>
      }
      footer={
        <DialogFooter>
          {goneAfter !== null ? (
            <Button type="button" onClick={() => onSuccess('gone')}>
              Done
            </Button>
          ) : (agents.length === 0 && !managed.isPending) || allAlreadyAttached ? (
            <Button type="button" variant="outline" onClick={onClose}>
              Close
            </Button>
          ) : (
            <>
              <Button type="button" variant="outline" onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              {failedAny && chosen.size === 0 ? (
                <Button
                  type="button"
                  onClick={() => (attachedAny ? onSuccess('attached') : onClose())}
                >
                  Done
                </Button>
              ) : (
                <Button
                  type="button"
                  disabled={busy || chosen.size === 0}
                  onClick={() => void attach()}
                >
                  {busy
                    ? 'Attaching…'
                    : chosen.size === 0
                      ? 'Attach'
                      : `Attach to ${agentsText(chosen.size)}`}
                </Button>
              )}
            </>
          )}
        </DialogFooter>
      }
    >
      <DialogContentArea className="max-h-[calc(100dvh-2rem-var(--modal-chrome,10rem))] gap-3 overflow-y-auto">
        {goneAfter !== null ? (
          <Alert>
            <AlertDescription>{stoppedSharingText(goneAfter)}</AlertDescription>
          </Alert>
        ) : managed.isError ? (
          <Alert variant="destructive">
            <AlertDescription>
              {failureText(managed.error, 'Could not read your agents.')}
            </AlertDescription>
          </Alert>
        ) : managed.isPending ? (
          <p className="text-sm text-foreground-muted">Loading your agents…</p>
        ) : agents.length === 0 ? (
          <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed border-border p-6 text-center">
            <p className="text-sm text-foreground-muted">
              You don&apos;t have any agents in this workspace yet.
            </p>
            <Button
              type="button"
              size="sm"
              onClick={() => {
                onClose();
                showAddAgentModal({ entryPoint: 'server_page', machine: null });
              }}
            >
              <Plus className="size-3.5" />
              New agent
            </Button>
          </div>
        ) : (
          <>
            {allAlreadyAttached && (
              <p className="text-sm text-foreground-muted">
                All your agents already have this skill.
              </p>
            )}
            <ul aria-label="Your agents" className="flex flex-col">
              {rows.map(({ agent, has, result, block, warning }) => {
                const checked = block?.kind === 'attached' || chosen.has(agent.agentId);
                const error = typeof result === 'string' ? result : null;
                return (
                  <li key={agent.agentId} className="flex flex-col gap-0.5 py-1.5">
                    <label className="flex items-center gap-2.5 text-sm text-foreground">
                      <Checkbox
                        checked={checked}
                        disabled={busy || block !== null || has?.isPending === true}
                        onCheckedChange={(on) => toggle(agent.agentId, on)}
                      />
                      <span className="min-w-0 truncate">{managedAgentLabel(agent)}</span>
                      {block && (
                        <span className="shrink-0 text-xs text-foreground-muted">{block.text}</span>
                      )}
                    </label>
                    {warning && (
                      <p className="pl-[26px] text-xs text-amber-800 emdark:text-amber-300">
                        {warning}
                      </p>
                    )}
                    {error && <p className="pl-[26px] text-xs text-destructive">{error}</p>}
                  </li>
                );
              })}
            </ul>
          </>
        )}
      </DialogContentArea>
    </ModalLayout>
  );
}
