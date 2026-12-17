import { Badge } from '@switch-console/chat-ui/primitives/badge';
import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@switch-console/chat-ui/primitives/tooltip';
import { type QueryClient, useQuery, useQueryClient } from '@tanstack/react-query';
import { Bot, type LucideIcon, Snowflake, Users } from 'lucide-react';
import type { ReactNode } from 'react';
import type { ConfirmActionDialogArgs } from '@renderer/lib/components/confirm-action-dialog';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import type {
  LibrarySkillAttachedAgent,
  LibrarySkillDetail,
  LibrarySkillSummary,
  SkillRemovalNotice,
  SkillRemovalPreview,
} from '@shared/core/switch-servers/skills';
import { invalidateSkills, removalNoticesKey, skillSharingKey } from './skill-queries';
import {
  agentsText,
  othersAgents,
  othersText,
  removalNoticeText,
  removeQuestionText,
  skillOwnerName,
  skillTimestamp,
  skillWhen,
} from './skill-sharing-model';

/**
 * The pieces the skill screens share once skills can be shared: the badges,
 * the callouts, the agent chips and the questions asked before a skill's reach
 * changes.
 */

/** Marks a skill everyone in the workspace can attach. `mine` says so in a tooltip. */
export function SharedBadge({ mine = false }: { mine?: boolean }) {
  const badge = (
    <Badge
      variant="outline"
      className="pointer-events-auto relative border-blue-500/30 bg-blue-500/10 text-blue-700 emdark:text-blue-300"
    >
      <Users />
      Shared
    </Badge>
  );
  if (!mine) return badge;
  return (
    <Tooltip>
      <TooltipTrigger render={badge} />
      <TooltipContent>
        Everyone in the workspace can see it and attach it to their agents. Only you change it.
      </TooltipContent>
    </Tooltip>
  );
}

/** Marks a copy kept after its skill stopped being shared. */
export function KeptBadge() {
  return (
    <Badge
      variant="outline"
      className="border-amber-500/50 bg-amber-500/10 text-amber-800 emdark:text-amber-200"
    >
      <Snowflake />
      No longer updated
    </Badge>
  );
}

/** "2 hours ago", or the date once it is over a week old, with the full time on hover. */
export function SkillWhen({ iso, now }: { iso: string; now: Date }) {
  return (
    <time dateTime={iso} title={skillTimestamp(iso)}>
      {skillWhen(iso, now)}
    </time>
  );
}

const CALLOUT_TONE = {
  neutral: 'border-border bg-card text-foreground-muted',
  amber: 'border-amber-500/30 bg-amber-500/5 text-amber-950 emdark:text-amber-100',
} as const;

/** A note under a skill's heading about who can change it and what reaches agents. */
export function SkillCallout({
  icon: Icon,
  tone = 'neutral',
  children,
}: {
  icon: LucideIcon;
  tone?: keyof typeof CALLOUT_TONE;
  children: ReactNode;
}) {
  return (
    <div
      data-skill-callout={tone}
      className={`flex items-start gap-2.5 rounded-lg border px-3 py-2 text-xs ${CALLOUT_TONE[tone]}`}
    >
      <Icon className="mt-0.5 size-3.5 shrink-0" />
      <p className="min-w-0">{children}</p>
    </div>
  );
}

/** The caller's agents that have a skill, as chips. */
export function SkillAgentChips({
  agents,
  onDetach,
  trailing,
}: {
  agents: readonly LibrarySkillAttachedAgent[];
  /** Offer Detach on each agent: a kept copy's page, where that is all there is to do. */
  onDetach?: (agent: LibrarySkillAttachedAgent) => void;
  /** Optional trailing chip (e.g. "+ Attach") rendered at the end of the chip row. */
  trailing?: ReactNode;
}) {
  return (
    <ul className="flex flex-wrap items-center gap-2">
      {agents.map((agent) => (
        <li
          key={agent.id}
          className="bg-muted/40 inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-foreground"
        >
          <Bot className="text-muted-foreground size-3.5" />
          {agent.displayName || agent.name}
          {agent.controllerSupportsSkills === false && (
            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-900 emdark:text-amber-200">
              not active yet
            </span>
          )}
          {onDetach && (
            <button
              type="button"
              className="ml-1 text-foreground-muted hover:text-destructive"
              aria-label={`Detach from ${agent.displayName || agent.name}`}
              onClick={() => onDetach(agent)}
            >
              Detach
            </button>
          )}
        </li>
      ))}
      {trailing && <li className="inline-flex">{trailing}</li>}
    </ul>
  );
}

type Question = Pick<
  ConfirmActionDialogArgs,
  'title' | 'description' | 'confirmLabel' | 'cancelLabel' | 'pendingLabel' | 'variant'
>;

type Asked = Pick<
  LibrarySkillSummary,
  'title' | 'hasScripts' | 'attachedAgentsCount' | 'othersAgentsCount' | 'othersPeopleCount'
>;

const lines = (first: ReactNode, second: ReactNode) => (
  <div className="flex flex-col gap-2">
    <p>{first}</p>
    <p>{second}</p>
  </div>
);

/** Asked before a skill is shared: what everyone gets, and that later changes reach them. */
export function shareQuestion(skill: Asked): Question {
  return {
    title: `Share "${skill.title}"?`,
    description: lines(
      'Everyone in the workspace will be able to see it and attach it to their agents. Only you can change it.',
      <>
        <strong>Every change you save reaches their agents</strong>
        {skill.hasScripts ? ', including its scripts.' : '.'}
      </>
    ),
    cancelLabel: 'Cancel',
    confirmLabel: 'Share',
    pendingLabel: 'Sharing…',
    variant: 'default',
  };
}

/**
 * Asked before a skill other people's agents have is made private. Null when
 * nobody else has it: there is nothing to warn about, so it just switches.
 */
export function makePrivateQuestion(skill: Asked): Question | null {
  if (othersAgents(skill) === 0) return null;
  return {
    title: `Make "${skill.title}" private?`,
    description: lines(
      <>
        It&apos;s on <strong>{othersText(skill)}</strong>. They keep the version they have now, but
        it stops getting your updates.
      </>,
      "Your own agents aren't affected."
    ),
    cancelLabel: 'Cancel',
    confirmLabel: 'Make private',
    pendingLabel: 'Making private…',
    variant: 'default',
  };
}

/** Asked before a skill is deleted: which agents lose it, and whose keep a copy. */
export function deleteQuestion(skill: Asked): Question {
  const own = skill.attachedAgentsCount;
  const base = {
    title: `Delete "${skill.title}"?`,
    cancelLabel: 'Cancel',
    confirmLabel: 'Delete',
    pendingLabel: 'Deleting…',
    variant: 'destructive',
  } as const;
  if (othersAgents(skill) === 0) {
    return {
      ...base,
      description:
        own > 0
          ? `It will be detached from ${agentsText(own)}. This cannot be undone.`
          : 'This cannot be undone.',
    };
  }
  return {
    ...base,
    description: lines(
      own > 0 ? (
        <>
          It will be removed from your <strong>{agentsText(own)}</strong> and deleted.
        </>
      ) : (
        'It will be deleted.'
      ),
      <>
        <strong>{othersText(skill)}</strong>{' '}
        {othersAgents(skill) === 1
          ? 'keeps the version it has now.'
          : 'keep the version they have now.'}{' '}
        It won&apos;t get updates.
      </>
    ),
  };
}

/**
 * Asked before a kept copy is detached. Unlike a shared skill it can't be
 * attached again, so this is the one detach that asks first.
 */
export function detachKeptQuestion(
  skill: Pick<LibrarySkillSummary, 'title' | 'attachedAgentsCount'>
): Question {
  const first =
    "It's no longer shared, so you won't be able to attach it again. Duplicate it first if you want to keep a copy.";
  return {
    title: `Detach "${skill.title}"?`,
    description:
      skill.attachedAgentsCount > 1
        ? lines(first, 'Your other agents that have it keep it.')
        : first,
    cancelLabel: 'Cancel',
    confirmLabel: 'Detach',
    pendingLabel: 'Detaching…',
    variant: 'destructive',
  };
}

/**
 * Copy a skill the caller can read into their own Library, and say so. The
 * copy is theirs and private; it is returned so the caller can open it.
 */
/** After duplicating someone else's skill: the header keys that change what an agent may do stay behind. */
export const HEADER_NOT_COPIED =
  "Tool permissions and hooks from its header aren't copied: edit it to add them.";

export async function duplicateToLibrary(
  queryClient: QueryClient,
  workspaceId: string,
  skill: Pick<LibrarySkillSummary, 'id' | 'kept' | 'ownerName' | 'ownerInWorkspace'>
): Promise<LibrarySkillDetail> {
  const copy = await rpc.workspaces.duplicateSkill({ workspaceId, skillId: skill.id });
  await invalidateSkills(queryClient, workspaceId);
  // A kept copy gets no updates anyway, so there is nothing more to give up.
  const updates = skill.kept ? '' : ` It won't get ${skillOwnerName(skill)}'s updates.`;
  toast({
    title: 'Duplicated to your Library.',
    // Someone else's skill comes over without those header keys (the server leaves them out).
    description: `"${copy.title}" is now yours and private.${updates} ${HEADER_NOT_COPIED}`,
  });
  return copy;
}

/** Asked before a workspace admin deletes a shared skill for everyone. */
export function removeQuestion(preview: SkillRemovalPreview): Question {
  const { title, body } = removeQuestionText(
    preview.title,
    preview.agentsCount,
    preview.peopleCount
  );
  return {
    title,
    description: body,
    cancelLabel: 'Cancel',
    confirmLabel: 'Delete for everyone',
    pendingLabel: 'Deleting…',
    variant: 'destructive',
  };
}

/** The caller's notices of skills a workspace admin removed, each with Dismiss. */
export function RemovalNoticeLines({
  notices,
  now,
  onDismiss,
}: {
  notices: readonly SkillRemovalNotice[];
  now: Date;
  onDismiss: (notice: SkillRemovalNotice) => void;
}) {
  if (notices.length === 0) return null;
  return (
    <ul aria-label="Removed skills" className="flex flex-col gap-2">
      {notices.map((notice) => (
        <li
          key={notice.id}
          className="bg-card flex items-start justify-between gap-3 rounded-md border border-border px-3 py-2 text-sm text-foreground-muted"
        >
          <span className="min-w-0">{removalNoticeText(notice, now)}</span>
          <Button type="button" variant="ghost" size="sm" onClick={() => onDismiss(notice)}>
            Dismiss
          </Button>
        </li>
      ))}
    </ul>
  );
}

/**
 * Whether the workspace has sharing off, and the caller's notices of skills a
 * workspace admin removed, for a server that can share skills.
 */
export function useSharingState(workspaceId: string | null, sharing: boolean) {
  const queryClient = useQueryClient();
  const setting = useQuery({
    queryKey: skillSharingKey(workspaceId ?? ''),
    queryFn: () => rpc.workspaces.getSkillSharingSetting({ workspaceId: workspaceId as string }),
    enabled: sharing && workspaceId !== null,
  });
  const notices = useQuery({
    queryKey: removalNoticesKey(workspaceId ?? ''),
    queryFn: () => rpc.workspaces.listSkillRemovalNotices({ workspaceId: workspaceId as string }),
    enabled: sharing && workspaceId !== null,
  });
  const dismissNotice = (notice: SkillRemovalNotice) => {
    if (!workspaceId) return;
    void rpc.workspaces
      .dismissSkillRemovalNotice({ workspaceId, noticeId: notice.id })
      // Said, and the notice stays, rather than quietly staying put.
      .catch((err: unknown) =>
        toast({
          title: "Couldn't dismiss the notice.",
          description: failureText(err, 'Try again in a moment.'),
          variant: 'destructive',
        })
      )
      .then(() => queryClient.invalidateQueries({ queryKey: removalNoticesKey(workspaceId) }));
  };
  return {
    sharingOff: sharing && setting.data?.membersCanShareSkills === false,
    // A failed read is said, never taken for "sharing on" or "no notices".
    settingError: setting.isError
      ? failureText(setting.error, 'Could not check whether skill sharing is on.')
      : null,
    notices: notices.data ?? [],
    noticesError: notices.isError
      ? failureText(notices.error, 'Could not load the notices of removed skills.')
      : null,
    retry: () => {
      void setting.refetch();
      void notices.refetch();
    },
    dismissNotice,
  };
}

/** A load that failed, with Try again, as the skill screens say it. */
export function LoadFailure({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
      <span className="min-w-0">{message}</span>
      <Button type="button" size="sm" variant="outline" onClick={onRetry}>
        Try again
      </Button>
    </div>
  );
}
