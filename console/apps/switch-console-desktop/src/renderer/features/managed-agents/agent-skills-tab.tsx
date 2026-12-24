import { LIST_PAGE_WIDTH } from '@switch-console/chat-ui/components/list-toolbar';
import { ServerPage, ServerTableEmpty } from '@switch-console/chat-ui/components/server-page';
import {
  OVER_COUNT_TEXT,
  agentRoomSkillDetailLine,
  agentRoomSkillOwnerLabel,
  agentRoomSkillStatusPill,
  isRoomOverCount,
} from '@switch-console/chat-ui/model/agent-room-skills';
import { skillDeliveryLine, skillDeliveryNote } from '@switch-console/chat-ui/model/skill-delivery';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ChevronRight, Copy, Hash, Lock, Plus, Snowflake, X } from 'lucide-react';
import { useState } from 'react';
import {
  agentRoomSkillsKey,
  agentSkillsKey,
  invalidateSkills,
  isSkillNotFound,
  skillsListKey,
  skillsScopeKey,
} from '@renderer/features/library/skill-queries';
import {
  keptRowText,
  outdatedControllerNotice,
  ownerAndUpdated,
  REMOVED_BY_ADMIN,
  SHARING_OFF_LINE,
  skillDate,
  skillOwnerName,
} from '@renderer/features/library/skill-sharing-model';
import {
  detachKeptQuestion,
  duplicateToLibrary,
  KeptBadge,
  LoadFailure,
  SharedBadge,
  useSharingState,
} from '@renderer/features/library/skill-sharing-parts';
import { openRoom } from '@renderer/features/switch-rooms/open-room';
import { roomTabStore } from '@renderer/features/switch-rooms/room-tab-store';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import type { ManagedMachine } from '@shared/core/managed-agents/managed-agents';
import type { LibrarySkillSummary } from '@shared/core/switch-servers/skills';

const SKILL_GONE = "This skill isn't available. Its owner may have stopped sharing it.";

/**
 * Managed agent → Skills section: the Library skills attached to this agent,
 * and a picker to attach more. Where the server can share skills (`sharing`),
 * the picker also offers the ones other people share, and a row says whose the
 * skill is, or that it is a copy kept after its skill stopped being shared.
 * System skills are intentionally omitted.
 */
export function AgentSkillsTab({
  serverId,
  workspaceId,
  agentId,
  agentName,
  machine,
  controllerSupportsSkills,
  skillsNote,
  sharing = false,
}: {
  serverId: string;
  workspaceId: string;
  agentId: string;
  agentName: string;
  machine?: ManagedMachine | null;
  controllerSupportsSkills?: boolean;
  /** What the agent's machine says of its skills as a whole (`skills_note`). */
  skillsNote?: string | null;
  /** Whether the connected server can share skills. Without it this is the private-only section. */
  sharing?: boolean;
}) {
  const queryClient = useQueryClient();
  const { navigate } = useNavigate();
  const confirm = useShowModal('confirmActionModal');
  const [selectedSkillId, setSelectedSkillId] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [duplicatingId, setDuplicatingId] = useState<string | null>(null);

  const { sharingOff, settingError, notices, noticesError, retry, dismissNotice } = useSharingState(
    workspaceId,
    sharing
  );
  // Skills a workspace admin removed from this agent: shown where they were.
  const removedHere = notices.filter((notice) =>
    notice.agents.some((agent) => agent.id === agentId)
  );

  const attached = useQuery({
    queryKey: agentSkillsKey(workspaceId, agentId),
    queryFn: () => rpc.workspaces.listAgentSkills({ workspaceId, agentId }),
  });

  const roomSkills = useQuery({
    queryKey: agentRoomSkillsKey(workspaceId, agentId),
    queryFn: () => rpc.workspaces.listAgentRoomSkills({ workspaceId, agentId }),
    retry: false,
  });
  const showRoomSkills =
    roomSkills.isFetched && !(roomSkills.isError && isSkillNotFound(roomSkills.error));
  const viewerId = switchServersStore.statusFor(serverId)?.user?.id ?? null;
  const roomsWithSkills = (roomSkills.data ?? []).filter((room) => room.skills.length > 0);

  // A server that can't share is not asked for a scope: it lists the caller's own.
  const library = useQuery({
    queryKey: sharing ? skillsScopeKey(workspaceId, 'all') : skillsListKey(workspaceId),
    queryFn: () =>
      rpc.workspaces.listSkills({ workspaceId, ...(sharing ? { scope: 'all' as const } : {}) }),
  });

  const invalidate = () => invalidateSkills(queryClient, workspaceId);

  const attach = useMutation({
    mutationFn: (skillId: string) =>
      rpc.workspaces.attachAgentSkill({ workspaceId, agentId, skillId }),
    onSuccess: async () => {
      setError(null);
      setSelectedSkillId('');
      await invalidate();
    },
    onError: async (err) => {
      if (sharing && isSkillNotFound(err)) {
        // Its owner stopped sharing it since the picker was filled.
        setError(SKILL_GONE);
        setSelectedSkillId('');
        await invalidate();
        return;
      }
      setError(failureText(err, 'Could not attach skill.'));
    },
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

  // A kept copy can't be attached again, so detaching one asks first.
  const askDetachKept = (skill: LibrarySkillSummary) =>
    confirm({
      ...detachKeptQuestion(skill),
      run: async () => {
        try {
          await rpc.workspaces.detachAgentSkill({ workspaceId, agentId, skillId: skill.id });
          setError(null);
        } catch (err) {
          setError(failureText(err, 'Could not detach skill.'));
        } finally {
          await invalidate();
        }
      },
    });

  const duplicate = async (skill: LibrarySkillSummary) => {
    setError(null);
    setDuplicatingId(skill.id);
    try {
      const copy = await duplicateToLibrary(queryClient, workspaceId, skill);
      navigate('library', { serverId, kind: 'skills', skillId: copy.id });
    } catch (err) {
      setError(failureText(err, 'Could not duplicate the skill.'));
      setDuplicatingId(null);
    }
  };

  const attachedList = attached.data ?? [];
  const attachedIds = new Set(attachedList.map((s) => s.id));
  const attachedSlugs = new Set(attachedList.map((s) => s.slug));
  const available = (library.data ?? []).filter((s) => !attachedIds.has(s.id));
  const own = available.filter((s) => s.canEdit);
  const shared = available.filter((s) => !s.canEdit);
  const now = new Date();
  const deliveryNote = skillDeliveryNote(skillsNote, 'machine');

  // An agent holds one skill per short name, so a second one can't be chosen.
  const option = (skill: LibrarySkillSummary, label: string) => {
    const taken = attachedSlugs.has(skill.slug);
    return (
      <option key={skill.id} value={skill.id} disabled={taken}>
        {taken ? `${label} · same name as an attached skill` : label}
      </option>
    );
  };

  return (
    <ServerPage
      width={LIST_PAGE_WIDTH}
      title="Skills"
      description={`Skills attached to ${agentName}. Installed only for Switch sessions; changes reach the agent from its next message.`}
    >
      <div className="flex flex-col gap-4">
        {error && (
          <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {error}
          </div>
        )}

        {settingError && <LoadFailure message={settingError} onRetry={retry} />}
        {noticesError && <LoadFailure message={noticesError} onRetry={retry} />}
        {sharingOff && (
          <div className="bg-muted/40 text-muted-foreground rounded-md border border-border px-3 py-2 text-sm">
            {SHARING_OFF_LINE}
          </div>
        )}

        {machine != null && controllerSupportsSkills === false ? (
          <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-900 emdark:text-amber-200">
            {outdatedControllerNotice(machine, attachedList.length > 0)}
          </div>
        ) : (
          attachedList.length > 0 &&
          machine?.state === 'offline' && (
            <div className="bg-muted/40 text-muted-foreground rounded-md border border-border px-3 py-2 text-sm">
              Waiting for {machine.name || "this agent's machine"} to come online. Attached skills
              {sharing ? ', and any updates to them,' : ''} will reach the agent from its next
              message once it reconnects.
            </div>
          )
        )}
        {deliveryNote && (
          <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-900 emdark:text-amber-200">
            {deliveryNote}
          </div>
        )}

        {showRoomSkills && (
          <h2 className="text-sm font-semibold text-foreground">Attached to this agent</h2>
        )}

        <div className="bg-card flex flex-wrap items-center gap-2 rounded-lg border border-border p-3">
          {library.isError ? (
            <div className="flex w-full items-center justify-between gap-3 text-xs text-destructive">
              <span>
                {failureText(
                  library.error,
                  sharing ? 'Could not load skills.' : 'Could not load your Library skills.'
                )}
              </span>
              <Button variant="outline" size="sm" onClick={() => void library.refetch()}>
                Try again
              </Button>
            </div>
          ) : library.isLoading ? (
            <span className="text-muted-foreground text-xs">
              {sharing ? 'Loading skills…' : 'Loading your Library skills…'}
            </span>
          ) : available.length > 0 ? (
            <>
              <select
                aria-label="Skill to attach"
                value={selectedSkillId}
                onChange={(e) => setSelectedSkillId(e.target.value)}
                className="border-input min-w-[220px] flex-1 rounded-md border bg-background px-3 py-1.5 text-sm text-foreground"
              >
                {sharing ? (
                  <>
                    <option value="">Choose a skill…</option>
                    {own.length > 0 && (
                      <optgroup label="Your skills">
                        {own.map((skill) => option(skill, `${skill.title} (${skill.slug})`))}
                      </optgroup>
                    )}
                    {shared.length > 0 && (
                      <optgroup label="Shared in the workspace">
                        {shared.map((skill) =>
                          option(
                            skill,
                            `${skill.title} (${skill.slug}) · ${skillOwnerName(skill)}${skill.hasScripts ? ' · includes scripts' : ''}`
                          )
                        )}
                      </optgroup>
                    )}
                  </>
                ) : (
                  <>
                    <option value="">Choose a skill from your Library…</option>
                    {available.map((skill) => (
                      <option key={skill.id} value={skill.id}>
                        {skill.title} ({skill.slug})
                      </option>
                    ))}
                  </>
                )}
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
                  ? sharing
                    ? // A copy kept on the agent isn't in the picker: don't say there's nothing.
                      attachedList.length > 0
                      ? 'No other skills to attach right now.'
                      : 'No skills to attach yet.'
                    : 'You have no skills in your Library yet.'
                  : sharing
                    ? 'Every skill you can use is already attached to this agent.'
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
        ) : attachedList.length === 0 && removedHere.length === 0 ? (
          <ServerTableEmpty>
            No skills attached yet. Attach a skill from your Library above so this agent can load it
            on demand.
          </ServerTableEmpty>
        ) : (
          <div className="bg-card divide-y divide-border overflow-hidden rounded-lg border border-border">
            {removedHere.map((notice) => (
              <div
                key={notice.id}
                data-agent-skill="removed"
                className="flex items-start justify-between gap-4 px-4 py-3"
              >
                <div className="min-w-0 text-sm">
                  <span className="font-medium text-foreground">{notice.skillTitle}</span>
                  <span className="text-muted-foreground">
                    {' · '}
                    {REMOVED_BY_ADMIN}
                    {skillDate(notice.removedAt, now)
                      ? ` · ${skillDate(notice.removedAt, now)}`
                      : ''}
                  </span>
                </div>
                <Button variant="ghost" size="sm" onClick={() => dismissNotice(notice)}>
                  Dismiss
                </Button>
              </div>
            ))}
            {attachedList.map((skill) => {
              const kept = sharing ? skill.kept : null;
              const delivery = skillDeliveryLine(
                { status: skill.delivery?.status, device_code: skill.delivery?.deviceCode },
                'machine'
              );
              return (
                <div
                  key={skill.id}
                  data-agent-skill={kept ? 'kept' : skill.canEdit ? 'own' : 'shared'}
                  className={`relative flex items-start justify-between gap-4 px-4 py-3 transition-colors ${
                    kept
                      ? 'bg-amber-500/5 ring-1 ring-amber-500/30 ring-inset hover:bg-amber-500/10'
                      : 'hover:bg-muted/40'
                  }`}
                >
                  <button
                    type="button"
                    aria-label={`Open ${skill.title}`}
                    onClick={() =>
                      navigate('library', {
                        serverId,
                        kind: 'skills',
                        skillId: skill.id,
                        // A kept copy is in no list, so its page leads back here.
                        ...(kept ? { fromAgent: { agentId, name: agentName } } : {}),
                      })
                    }
                    className="focus-visible:ring-ring absolute inset-0 cursor-pointer rounded-none focus-visible:ring-2 focus-visible:outline-none focus-visible:ring-inset"
                  />
                  <div className="pointer-events-none relative min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      {kept && (
                        <Snowflake className="size-3.5 shrink-0 text-amber-700 emdark:text-amber-300" />
                      )}
                      <span className="font-medium text-foreground">{skill.title}</span>
                      <span className="text-muted-foreground font-mono text-xs">{skill.slug}</span>
                      {kept ? <KeptBadge /> : sharing && !skill.canEdit && <SharedBadge />}
                    </div>
                    {sharing && (
                      <p className="text-muted-foreground mt-0.5 text-xs">
                        {kept
                          ? keptRowText(kept, skill.updatedAt, now)
                          : skill.canEdit
                            ? 'Yours'
                            : `By ${ownerAndUpdated(skill, now)}${
                                skill.hasScripts ? ' · includes scripts' : ''
                              }`}
                      </p>
                    )}
                    {skill.description && (
                      <p className="text-muted-foreground mt-0.5 text-xs">{skill.description}</p>
                    )}
                    {delivery && (
                      <p
                        data-skill-delivery={skill.delivery?.status ?? undefined}
                        // A warning's tint, as the notice above: a skill that didn't load stands out.
                        className="mt-0.5 text-xs text-amber-800 emdark:text-amber-300"
                      >
                        {delivery}
                      </p>
                    )}
                  </div>
                  <div className="relative z-10 flex shrink-0 flex-wrap items-center justify-end gap-2">
                    {kept && (
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={duplicatingId !== null}
                        onClick={() => void duplicate(skill)}
                      >
                        <Copy className="size-3.5" />
                        {duplicatingId === skill.id ? 'Duplicating…' : 'Duplicate to my Library'}
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={detach.isPending}
                      onClick={() => (kept ? askDetachKept(skill) : detach.mutate(skill.id))}
                      title="Detach skill"
                    >
                      <X className="size-4" />
                      Detach
                    </Button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {showRoomSkills && (
          <section aria-label="From rooms" className="mt-4 flex flex-col gap-3">
            <div>
              <h2 className="text-sm font-semibold text-foreground">From rooms</h2>
              <p className="text-muted-foreground mt-0.5 text-xs">
                Skills attached to rooms {agentName} belongs to. Sent to the agent only while in
                that room; manage them in each room’s Resources tab.
              </p>
            </div>

            {roomSkills.isFetching && !roomSkills.isSuccess ? (
              <div className="text-muted-foreground py-4 text-sm">Loading room skills…</div>
            ) : roomSkills.isError ? (
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
                <span>{failureText(roomSkills.error, 'Could not load skills from rooms.')}</span>
                <Button variant="outline" size="sm" onClick={() => void roomSkills.refetch()}>
                  Retry
                </Button>
              </div>
            ) : roomsWithSkills.length === 0 ? (
              <p className="text-muted-foreground text-sm">
                None of {agentName}’s rooms have skills attached yet.
              </p>
            ) : (
              <div className="flex flex-col gap-3">
                {roomsWithSkills.map((room) => {
                  const wholeRoomOverCount = isRoomOverCount(room.skills);
                  return (
                    <div
                      key={room.roomId}
                      data-agent-room-skills={room.roomId}
                      className="bg-card overflow-hidden rounded-lg border border-border"
                    >
                      <div className="bg-muted/40 flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2">
                        <div className="flex min-w-0 items-center gap-1.5 text-xs font-semibold text-foreground">
                          <Hash className="text-muted-foreground size-3.5 shrink-0" />
                          <span className="truncate">Only in #{room.roomName}</span>
                          {room.bridge && (
                            <span className="text-muted-foreground font-normal">
                              · {room.bridge}
                            </span>
                          )}
                        </div>
                        <button
                          type="button"
                          onClick={() => {
                            roomTabStore.setTab(room.roomId, 'resources');
                            void openRoom(room.roomId);
                          }}
                          className="text-muted-foreground inline-flex shrink-0 cursor-pointer items-center gap-0.5 text-xs font-medium transition-colors hover:text-foreground"
                        >
                          Manage in room
                          <ChevronRight className="size-3.5" />
                        </button>
                      </div>

                      {wholeRoomOverCount && (
                        <div
                          role="status"
                          className="border-b border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-900 emdark:text-amber-200"
                        >
                          {OVER_COUNT_TEXT}
                        </div>
                      )}

                      <div className="divide-y divide-border">
                        {room.skills.map((skill) => {
                          const pill = agentRoomSkillStatusPill(skill.status, 'machine');
                          const detailLine = agentRoomSkillDetailLine({
                            status: skill.status,
                            slug: skill.slug,
                            roomName: room.roomName,
                            agentName,
                            roomBannerShown: wholeRoomOverCount,
                          });
                          return (
                            <div
                              key={`${room.roomId}:${skill.id}`}
                              data-agent-room-skill={skill.status}
                              className="hover:bg-muted/40 relative px-4 py-3 transition-colors"
                            >
                              <button
                                type="button"
                                aria-label={`Open ${skill.title}`}
                                onClick={() =>
                                  navigate('library', {
                                    serverId,
                                    kind: 'skills',
                                    skillId: skill.id,
                                  })
                                }
                                className="focus-visible:ring-ring absolute inset-0 cursor-pointer rounded-none focus-visible:ring-2 focus-visible:outline-none focus-visible:ring-inset"
                              />
                              <div className="pointer-events-none relative min-w-0">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span
                                    className={`font-medium ${
                                      pill.strikeTitle
                                        ? 'text-muted-foreground line-through'
                                        : 'text-foreground'
                                    }`}
                                  >
                                    {skill.title}
                                  </span>
                                  <span className="text-muted-foreground font-mono text-xs">
                                    {skill.slug}
                                  </span>
                                  {skill.onlyOwnerAgents && (
                                    <span className="text-muted-foreground inline-flex items-center gap-1 rounded-full border border-border bg-background px-2 py-0.5 text-[11px] font-medium">
                                      <Lock className="size-3" />
                                      Only your agents
                                    </span>
                                  )}
                                  <span
                                    className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                                      pill.tone === 'warning'
                                        ? 'border-amber-500/40 bg-amber-500/10 text-amber-900 emdark:text-amber-200'
                                        : 'bg-muted/40 text-muted-foreground border-border'
                                    }`}
                                  >
                                    {pill.label}
                                  </span>
                                </div>
                                <p className="text-muted-foreground mt-0.5 text-xs">
                                  {agentRoomSkillOwnerLabel(skill.owner, viewerId)}
                                  {skill.hasScripts ? ' · includes scripts' : ''}
                                  {skill.description ? ` · ${skill.description}` : ''}
                                </p>
                                {detailLine && (
                                  <p className="text-muted-foreground mt-1 text-xs">{detailLine}</p>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        )}
      </div>
    </ServerPage>
  );
}
