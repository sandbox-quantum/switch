import { SkillAttachPicker } from '@switch-console/chat-ui/components/skill-attach-picker';
import {
  formatAttachBlockReason,
  listedNames,
  type SkillAttachCandidate,
  type SkillAttachPlaceKind,
} from '@switch-console/chat-ui/model/skill-attach-picker';
import { Alert, AlertDescription } from '@switch-console/chat-ui/primitives/alert';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { useQueryClient } from '@tanstack/react-query';
import { Plus } from 'lucide-react';
import { useState } from 'react';
import { managedAgentLabel } from '@renderer/features/managed-agents/managed-agent-state';
import { CONSOLE_PARTICIPANT_MARKS } from '@renderer/lib/components/participant-picker';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { type BaseModalProps, useShowModal } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import { ModalLayout } from '@renderer/lib/ui/modal-layout';
import { isCloudMachine, type ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { providerDisplayName } from '@shared/core/providers/agent-provider-registry';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';
import { invalidateSkills, isSkillNotFound } from './skill-queries';
import {
  agentsText,
  attachSuccessToast,
  ownerAndUpdated,
  stoppedSharingText,
} from './skill-sharing-model';
import { useAttachTargets } from './use-attach-targets';

/** `gone`: the skill stopped being shared (or was deleted) while the dialog was open. */
export type AttachSkillResult = 'attached' | 'gone';

const ATTACH_PICKER_INPUT = 'skill-attach-agents';

function placeKindFor(agent: ManagedAgentView): SkillAttachPlaceKind {
  if (agent.machine && isCloudMachine(agent.machine)) return 'cloud';
  if (agent.machine?.kind === 'console') return 'console';
  return 'controller';
}

function providerLabelFor(agent: ManagedAgentView): string {
  const provider = agent.definition?.provider;
  if (!provider) return '';
  try {
    return providerDisplayName(provider) ?? provider;
  } catch {
    return provider;
  }
}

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
 * Attach a skill (own or shared) to several of the caller's agents at once,
 * using the shared chip-field picker. Agents that can't take it appear greyed
 * out with the reason; old-controller agents are grouped under one header and
 * trigger a single grouped notice per machine when picked.
 */
export function AttachSkillModal({ serverId, workspaceId, skill, onSuccess, onClose }: Props) {
  const queryClient = useQueryClient();
  const showAddAgentModal = useShowModal('addAgentModal');
  const targets = useAttachTargets(serverId, workspaceId, skill);
  const { agents } = targets;
  const [pickedIds, setPickedIds] = useState<string[]>([]);
  // What each attempt came to: true once attached here, else why it failed.
  const [outcome, setOutcome] = useState<Readonly<Record<string, true | string>>>({});
  const [busy, setBusy] = useState(false);
  // The agents that got the skill before it stopped being shared (or was deleted).
  const [goneAfter, setGoneAfter] = useState<readonly string[] | null>(null);
  // Only "Done" closes it then, so the page behind always learns the skill is gone.
  useCloseGuard(busy || goneAfter !== null);

  const loading = targets.isPending || targets.rows.some((row) => row.isPending);
  const succeededLabels = agents
    .filter((agent) => outcome[agent.agentId] === true)
    .map(managedAgentLabel);
  const failedEntries = agents
    .filter((agent) => typeof outcome[agent.agentId] === 'string')
    .map((agent) => ({
      agentId: agent.agentId,
      label: managedAgentLabel(agent),
      reason: outcome[agent.agentId] as string,
    }));
  const attachedAny = succeededLabels.length > 0;
  const failedAny = failedEntries.length > 0;

  const candidates: SkillAttachCandidate[] = targets.rows.map((row) => {
    const result = outcome[row.agent.agentId];
    const blockReason =
      result === true
        ? 'Attached just now'
        : row.block !== null
          ? formatAttachBlockReason(row.block.text)
          : null;
    return {
      id: row.agent.agentId,
      name: row.label,
      uniqueName: row.agent.name !== row.label ? row.agent.name : null,
      iconUrl: row.agent.iconUrl ?? null,
      provider: providerLabelFor(row.agent),
      placeName: row.agent.machine?.name ?? null,
      placeKind: placeKindFor(row.agent),
      oldController: row.agent.controllerSupportsSkills === false,
      blockReason,
    };
  });

  const allAlreadyAttached =
    !loading &&
    targets.rows.length > 0 &&
    !attachedAny &&
    !failedAny &&
    targets.rows.every((row) => row.block?.kind === 'attached');

  const handlePickedChange = (nextIds: string[]) => {
    setPickedIds(nextIds);
    // Clear error lines for failed agents the user removed from the picks.
    if (failedAny) {
      const nextSet = new Set(nextIds);
      const cleaned: Record<string, true | string> = {};
      for (const [id, value] of Object.entries(outcome)) {
        if (value === true || nextSet.has(id)) cleaned[id] = value;
      }
      setOutcome(cleaned);
    }
  };

  const finishOrClose = () => {
    if (busy || goneAfter !== null) return;
    if (attachedAny) {
      const succeeded = agents
        .filter((agent) => outcome[agent.agentId] === true)
        .map((agent) => ({
          label: managedAgentLabel(agent),
          controllerSupportsSkills: agent.controllerSupportsSkills,
          machine: agent.machine,
        }));
      if (succeeded.length > 0) {
        toast(attachSuccessToast(succeeded));
      }
      onSuccess('attached');
    } else {
      onClose();
    }
  };

  const attach = async () => {
    if (pickedIds.length === 0) return;
    setBusy(true);
    const next: Record<string, true | string> = { ...outcome };
    const newlyAttachedIds: string[] = [];
    let gone = false;
    for (const agentId of pickedIds) {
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
    // Failed agents stay as chips with their error so the user can retry or remove them.
    setOutcome(next);
    setPickedIds(pickedIds.filter((id) => next[id] !== true));
    setBusy(false);
  };

  const now = new Date();
  const none = !targets.isPending && !targets.isError && agents.length === 0;
  const closeOnly = targets.isError || none || allAlreadyAttached;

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
          ) : closeOnly ? (
            <Button type="button" variant="outline" onClick={finishOrClose}>
              Close
            </Button>
          ) : (
            <>
              <Button type="button" variant="outline" onClick={finishOrClose} disabled={busy}>
                {failedAny || attachedAny ? 'Done' : 'Cancel'}
              </Button>
              {(!attachedAny || pickedIds.length > 0) && (
                <Button
                  type="button"
                  disabled={busy || loading || pickedIds.length === 0}
                  onClick={() => void attach()}
                >
                  {busy
                    ? 'Attaching…'
                    : failedAny && pickedIds.length > 0
                      ? 'Try again'
                      : pickedIds.length === 0
                        ? 'Attach'
                        : `Attach to ${agentsText(pickedIds.length)}`}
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
        ) : targets.isError ? (
          <Alert variant="destructive">
            <AlertDescription>
              {failureText(targets.error, 'Could not read your agents.')}
            </AlertDescription>
          </Alert>
        ) : none ? (
          <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed border-border p-6 text-center">
            <p className="text-sm text-foreground-muted">
              You don&apos;t have any agents in this workspace yet.
            </p>
            <Button
              type="button"
              size="sm"
              onClick={() => {
                onClose();
                showAddAgentModal({ entryPoint: 'skill_page', machine: null });
              }}
            >
              <Plus className="size-3.5" />
              New agent
            </Button>
          </div>
        ) : (
          <>
            <SkillAttachPicker
              candidates={candidates}
              pickedIds={pickedIds}
              onChange={handlePickedChange}
              serverId={serverId}
              inputId={ATTACH_PICKER_INPUT}
              loading={loading}
              disabled={allAlreadyAttached}
              busy={busy}
              autoFocus={!allAlreadyAttached && !loading}
              vocabulary="machine"
              marks={CONSOLE_PARTICIPANT_MARKS}
            />
            {allAlreadyAttached && (
              <p className="text-xs text-foreground-muted">
                All your agents already have this skill.
              </p>
            )}
            {succeededLabels.length > 0 && (
              <p className="text-xs text-foreground-muted">
                Attached to {listedNames(succeededLabels)}.
              </p>
            )}
            {failedEntries.map((entry) => (
              <p key={entry.agentId} role="alert" className="text-xs text-destructive">
                {entry.label} was not attached: {entry.reason}
              </p>
            ))}
          </>
        )}
      </DialogContentArea>
    </ModalLayout>
  );
}
