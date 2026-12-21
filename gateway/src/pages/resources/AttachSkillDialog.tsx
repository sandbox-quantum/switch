import { SkillAttachPicker } from "@switch-console/chat-ui/components/skill-attach-picker";
import {
  formatAttachBlockReason,
  listedNames,
  type SkillAttachCandidate,
  type SkillAttachPlaceKind,
} from "@switch-console/chat-ui/model/skill-attach-picker";
import { Alert, AlertDescription } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@switch-console/chat-ui/primitives/dialog";
import { useQuery } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { useState } from "react";
import { Link as RouterLink } from "react-router";
import type { ManagedAgent } from "@switch-console/switch-client/contracts/management";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { managementClient, skillsClient } from "../../data/clients";
import { providerLabel } from "../../data/management";
import { PROVIDERS_KEY } from "../ai-providers/DeviceProviders";
import { WEB_PARTICIPANT_MARKS } from "../chats/WebChatHost";
import { WEB_SERVER_ID } from "../chats/webServer";
import { formatSkillApiError } from "./skillFiles";
import {
  agentsText,
  attachSuccessNotice,
  canEdit,
  isSkillGone,
  ownerAndUpdated,
  stoppedSharingText,
} from "./skillSharing";
import { managedAgentLabel, useAttachTargets } from "./useAttachTargets";

/** `gone`: the skill stopped being shared (or was deleted) while the dialog was open. */
export type AttachSkillResult = "attached" | "gone";

const ATTACH_PICKER_INPUT = "skill-attach-agents";

function placeKindFor(agent: ManagedAgent): SkillAttachPlaceKind {
  if (agent.controller_kind === "ec2") return "cloud";
  if (agent.controller_kind === "console") return "console";
  return "controller";
}

interface Props {
  skill: Pick<
    SkillSummary,
    "id" | "slug" | "title" | "can_edit" | "owner_name" | "owner_in_workspace" | "updated_at" | "has_scripts"
  >;
  onClose: () => void;
  /** Called in place of `onClose` once something came of it. */
  onDone: (result: AttachSkillResult, notice?: string) => void;
}

/**
 * Attach a skill (own or shared) to several of the viewer's agents at once,
 * using the shared chip-field picker. Agents that can't take it appear greyed
 * out with the reason; old-controller agents are grouped under one header and
 * trigger a single grouped notice per device when picked. Mount it to open it.
 */
export default function AttachSkillDialog({ skill, onClose, onDone }: Props) {
  const own = canEdit(skill);
  const targets = useAttachTargets(skill);
  const { agents, loadError } = targets;
  const providersQuery = useQuery({
    queryKey: [...PROVIDERS_KEY, "catalogue"],
    queryFn: () => managementClient.providers(),
    staleTime: 5 * 60_000,
  });
  const providers = providersQuery.data ?? [];
  const [pickedIds, setPickedIds] = useState<string[]>([]);
  // What each attempt came to: true once attached here, else why it failed.
  const [outcome, setOutcome] = useState<Readonly<Record<string, true | string>>>({});
  const [busy, setBusy] = useState(false);
  // The agents that got the skill before it stopped being shared, once it has.
  const [goneAfter, setGoneAfter] = useState<readonly string[] | null>(null);

  const loading = targets.isPending;
  const anyRowPending = targets.rows.some((row) => row.isPending);
  const agentList = agents ?? [];
  const succeededLabels = agentList
    .filter((agent) => outcome[agent.agent_id] === true)
    .map(managedAgentLabel);
  const failedEntries = agentList
    .filter((agent) => typeof outcome[agent.agent_id] === "string")
    .map((agent) => ({
      agentId: agent.agent_id,
      label: managedAgentLabel(agent),
      reason: outcome[agent.agent_id] as string,
    }));
  const attachedAny = succeededLabels.length > 0;
  const failedAny = failedEntries.length > 0;

  const candidates: SkillAttachCandidate[] = targets.rows.map((row) => {
    const result = outcome[row.agent.agent_id];
    const blockReason =
      result === true
        ? "Attached just now"
        : row.block !== null
          ? formatAttachBlockReason(row.block.text)
          : null;
    return {
      id: row.agent.agent_id,
      name: row.label,
      uniqueName: row.agent.name !== row.label ? row.agent.name : null,
      iconUrl: row.agent.icon_url ?? null,
      provider: row.agent.definition?.provider
        ? providerLabel(providers, row.agent.definition.provider)
        : "",
      placeName: row.agent.controller_name ?? null,
      placeKind: placeKindFor(row.agent),
      oldController: row.agent.controller_supports_skills === false,
      blockReason,
      loading: row.isPending,
    };
  });

  const allAlreadyAttached =
    !loading &&
    !anyRowPending &&
    targets.rows.length > 0 &&
    !attachedAny &&
    !failedAny &&
    targets.rows.every((row) => row.block?.kind === "attached");

  const handlePickedChange = (nextIds: string[]) => {
    setPickedIds(nextIds);
    if (failedAny) {
      const nextSet = new Set(nextIds);
      const cleaned: Record<string, true | string> = {};
      for (const [id, value] of Object.entries(outcome)) {
        if (value === true || nextSet.has(id)) cleaned[id] = value;
      }
      setOutcome(cleaned);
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
        await skillsClient.attachToAgent(agentId, skill.id);
        next[agentId] = true;
        newlyAttachedIds.push(agentId);
      } catch (err) {
        if (isSkillGone(err)) {
          gone = true;
          break;
        }
        next[agentId] = formatSkillApiError(err, "Could not attach the skill.");
      }
    }
    if (gone) {
      if (own) {
        onDone("gone", "This skill was deleted.");
        return;
      }
      const got = agentList.filter((agent) => next[agent.agent_id] === true).map(managedAgentLabel);
      if (got.length === 0) {
        onDone("gone");
        return;
      }
      // Those agents hold a copy now; say which rather than drop them silently.
      setGoneAfter(got);
      setBusy(false);
      return;
    }
    if (Object.values(next).every((each) => each === true)) {
      const attachedAgents = agentList
        .filter((agent) => newlyAttachedIds.includes(agent.agent_id))
        .map((agent) => ({
          label: managedAgentLabel(agent),
          controller_supports_skills: agent.controller_supports_skills,
          controller_kind: agent.controller_kind,
          controller_name: agent.controller_name,
        }));
      onDone("attached", attachedAgents.length > 0 ? attachSuccessNotice(attachedAgents) : undefined);
      return;
    }
    // Failed agents stay as chips with their error so the user can retry or remove them.
    setOutcome(next);
    setPickedIds(pickedIds.filter((id) => next[id] !== true));
    setBusy(false);
  };

  // Once the skill is gone only "Done" closes it, so the page behind always learns.
  const close = () => {
    if (busy || goneAfter !== null) return;
    if (attachedAny) {
      const succeeded = agentList
        .filter((agent) => outcome[agent.agent_id] === true)
        .map((agent) => ({
          label: managedAgentLabel(agent),
          controller_supports_skills: agent.controller_supports_skills,
          controller_kind: agent.controller_kind,
          controller_name: agent.controller_name,
        }));
      onDone("attached", succeeded.length > 0 ? attachSuccessNotice(succeeded) : undefined);
    } else {
      onClose();
    }
  };

  const none = agents !== null && agents.length === 0;
  const closeOnly = Boolean(loadError) || none || allAlreadyAttached;

  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) close();
      }}
    >
      <DialogContent className="sm:max-w-[460px]">
        <DialogHeader
          showCloseButton={!busy && goneAfter === null}
          className="flex-col items-start gap-1 text-left"
        >
          <DialogTitle>Attach &ldquo;{skill.title}&rdquo;</DialogTitle>
          <DialogDescription>
            {own ? (
              <>
                Yours
                {skill.has_scripts && (
                  <>
                    {" · "}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
                . Changes you save reach these agents automatically.
              </>
            ) : (
              <>
                By {ownerAndUpdated(skill)}
                {skill.has_scripts && (
                  <>
                    {" · "}
                    <strong className="font-medium text-foreground">includes scripts</strong>
                  </>
                )}
                . Updates reach these agents automatically.
              </>
            )}
          </DialogDescription>
        </DialogHeader>

        <DialogContentArea className="gap-3">
          {goneAfter !== null ? (
            <Alert>
              <AlertDescription>{stoppedSharingText(goneAfter)}</AlertDescription>
            </Alert>
          ) : loadError ? (
            <Alert variant="destructive">
              <AlertDescription>{loadError}</AlertDescription>
            </Alert>
          ) : none ? (
            <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed border-border p-6 text-center">
              <p className="text-sm text-foreground-muted">
                You don&apos;t have any agents in this workspace yet.
              </p>
              <Button
                size="sm"
                nativeButton={false}
                render={<RouterLink to="/agents" />}
                onClick={close}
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
                serverId={WEB_SERVER_ID}
                inputId={ATTACH_PICKER_INPUT}
                loading={loading}
                disabled={allAlreadyAttached}
                busy={busy}
                autoFocus={!allAlreadyAttached}
                vocabulary="device"
                marks={WEB_PARTICIPANT_MARKS}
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

        <DialogFooter>
          {goneAfter !== null ? (
            <Button type="button" onClick={() => onDone("gone")}>
              Done
            </Button>
          ) : closeOnly ? (
            <Button type="button" variant="outline" onClick={close}>
              Close
            </Button>
          ) : (
            <>
              <Button type="button" variant="outline" onClick={close} disabled={busy}>
                {failedAny || attachedAny ? "Done" : "Cancel"}
              </Button>
              {(!attachedAny || pickedIds.length > 0) && (
                <Button
                  type="button"
                  disabled={busy || loading || pickedIds.length === 0}
                  onClick={() => void attach()}
                >
                  {busy
                    ? "Attaching…"
                    : failedAny && pickedIds.length > 0
                      ? "Try again"
                      : pickedIds.length === 0
                        ? "Attach"
                        : `Attach to ${agentsText(pickedIds.length)}`}
                </Button>
              )}
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
