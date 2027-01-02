import type { RoomSkill } from '@switch-console/switch-client/contracts/skills';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Loader2, Lock, Plus, Search, Sparkles, X } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type { RoomSkillsHost } from '../contracts/room-settings';
import { cn } from '../model/cn';
import {
  groupRoomSkillChoices,
  FORMER_MEMBER,
  ROOM_SKILL_LIMIT,
  roomSkillLimitText,
  type RoomSkillChoice,
  roomAgentsNeedingUpdate,
  roomSkillAttachNotices,
  roomSkillChoiceDetail,
  roomSkillReachLine,
} from '../model/room-skills';
import { Button } from '../primitives/button';
import { Checkbox } from '../primitives/checkbox';
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import { InfoTooltip } from '../primitives/info-tooltip';
import { Input } from '../primitives/input';
import { OpensMark } from './row-access';

export const roomSkillsKey = (scope: string, roomId: string) => ['room-skills', scope, roomId];

const PILL =
  'inline-flex shrink-0 items-center gap-1 rounded-md border border-border px-1.5 py-px text-[11px] text-foreground-muted';

function SlugPill({ slug }: { slug: string }) {
  return (
    <span className="rounded-md border border-border bg-[var(--fill)] px-1.5 py-px font-mono text-[11px] text-foreground-muted">
      {slug}
    </span>
  );
}

function OnlyYourAgents() {
  return (
    <span className={PILL}>
      <Lock className="size-3" />
      Only your agents
    </span>
  );
}

function updatedOn(iso: string): string {
  const when = new Date(iso);
  return Number.isNaN(when.getTime())
    ? iso
    : when.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

/**
 * The room's skills, first among its Resources: what each sends to the
 * viewer's own agents here, and for anyone else's only how many there are.
 * The room's owner and room admins attach; a skill's owner may take theirs
 * off. Shown only where the server has skills on rooms (`canAttach` set).
 */
export function RoomSkillsSection({
  scope,
  roomId,
  roomName,
  canAttach,
  readOnly,
  viewerId,
  skills: host,
  describe,
}: {
  /** Scopes the room's reads in the query cache: its workspace. */
  scope: string;
  roomId: string;
  roomName: string;
  canAttach: boolean;
  /** Archived or frozen: its skills don't change, and the room says why itself. */
  readOnly: boolean;
  viewerId: string | null;
  skills: RoomSkillsHost;
  describe: (cause: unknown, fallback: string) => string;
}) {
  const queryClient = useQueryClient();
  const key = roomSkillsKey(scope, roomId);
  const listed = useQuery({ queryKey: key, queryFn: () => host.list() });
  const [picking, setPicking] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const skills = listed.data ?? [];
  const limit = useQuery({
    queryKey: ['room-skill-limit', scope],
    queryFn: () => host.maxSkillsPerRoom?.() ?? Promise.resolve(ROOM_SKILL_LIMIT),
    staleTime: 60_000,
  });
  const max = limit.data ?? ROOM_SKILL_LIMIT;
  const full = skills.length >= max;

  async function detach(skill: RoomSkill) {
    setBusy(skill.id);
    setError(null);
    try {
      await host.detach(skill.id);
      await queryClient.invalidateQueries({ queryKey: key });
    } catch (cause) {
      setError(describe(cause, `Could not detach ${skill.title}.`));
    } finally {
      setBusy(null);
    }
  }

  return (
    <section aria-label="Skills" className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-1.5">
          <h2 className="text-sm font-semibold text-foreground">Skills</h2>
          <InfoTooltip
            label="What are skills?"
            content="Reusable instructions and scripts attached to this room. Sent to agents in this room when their session is idle."
          />
        </div>
        {canAttach && !readOnly && (
          <Button
            variant="outline"
            size="sm"
            disabled={full}
            title={full ? roomSkillLimitText(max) : undefined}
            onClick={() => setPicking(true)}
          >
            <Plus className="size-3.5" />
            Attach skill
          </Button>
        )}
      </div>
      {!canAttach && !readOnly && (
        <p className="text-xs text-foreground-muted">
          Only the room owner and room admins can attach skills here.
        </p>
      )}
      {listed.isPending ? (
        <Loader2 className="size-4 animate-spin text-foreground-muted" />
      ) : listed.isError ? (
        <div className="flex items-center gap-2">
          <p className="text-xs text-destructive">
            {describe(listed.error, 'Could not list this room’s skills.')}
          </p>
          <Button variant="outline" size="sm" onClick={() => void listed.refetch()}>
            Retry
          </Button>
        </div>
      ) : skills.length === 0 ? (
        <p className="text-sm text-foreground-muted">
          {canAttach && !readOnly
            ? 'No skills attached. Attach a skill so agents in this room can use it.'
            : 'No skills attached.'}
        </p>
      ) : (
        <div className="divide-y divide-border overflow-hidden rounded-[10px] border border-border">
          {skills.map((skill) => (
            <RoomSkillRow
              key={skill.id}
              skill={skill}
              mine={viewerId !== null && skill.owner.id === viewerId}
              vocabulary={host.vocabulary}
              busy={busy === skill.id}
              onOpen={() => host.openSkill(skill.id)}
              onDetach={skill.can_detach && !readOnly ? () => void detach(skill) : null}
            />
          ))}
        </div>
      )}
      {error !== null && <p className="text-xs text-destructive">{error}</p>}
      {picking && (
        <AttachRoomSkillsDialog
          scope={scope}
          roomName={roomName}
          host={host}
          attached={skills}
          describe={describe}
          onClose={() => setPicking(false)}
          onAttached={() => void queryClient.invalidateQueries({ queryKey: key })}
        />
      )}
    </section>
  );
}

function RoomSkillRow({
  skill,
  mine,
  vocabulary,
  busy,
  onOpen,
  onDetach,
}: {
  skill: RoomSkill;
  mine: boolean;
  vocabulary: RoomSkillsHost['vocabulary'];
  busy: boolean;
  onOpen: () => void;
  onDetach: (() => void) | null;
}) {
  const meta = [
    mine ? 'Yours' : `By ${skill.owner.name ?? FORMER_MEMBER}`,
    skill.has_scripts ? 'includes scripts' : null,
  ].filter(Boolean);
  const reach = roomSkillReachLine(skill, vocabulary);
  const label = `Detach ${skill.title}`;
  return (
    <div className="flex items-center gap-2 px-3.5 py-2.5">
      <button
        type="button"
        className="flex min-w-0 flex-1 cursor-pointer items-center gap-3 text-left"
        onClick={onOpen}
      >
        <Sparkles className="size-4 shrink-0 text-foreground-muted" />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex flex-wrap items-center gap-1.5">
            <span className="text-sm font-medium text-foreground">{skill.title}</span>
            <SlugPill slug={skill.name} />
            {skill.only_owner_agents ? (
              <OnlyYourAgents />
            ) : skill.shared ? (
              <span className={PILL}>Shared</span>
            ) : null}
          </span>
          <span className="truncate text-xs text-foreground-muted">
            {[...meta, skill.description].filter(Boolean).join(' · ')}
          </span>
          {reach.length > 0 && (
            <span className="text-xs text-foreground-muted">{reach.join(' · ')}</span>
          )}
        </span>
        <OpensMark />
      </button>
      {onDetach && (
        <Button
          variant="ghost"
          size="icon-xs"
          className="shrink-0"
          aria-label={label}
          title={label}
          disabled={busy}
          onClick={onDetach}
        >
          {busy ? <Loader2 className="animate-spin" /> : <X />}
        </Button>
      )}
    </div>
  );
}

/**
 * Pick skills to put on the room, as a list with a box per skill: shared ones
 * first, then private ones and those with scripts (with what that means
 * below), then what can't go on and why. Attaches one at a time; a refusal
 * leaves the rest picked and the dialog open.
 */
function AttachRoomSkillsDialog({
  scope,
  roomName,
  host,
  attached,
  describe,
  onClose,
  onAttached,
}: {
  scope: string;
  roomName: string;
  host: RoomSkillsHost;
  attached: RoomSkill[];
  describe: (cause: unknown, fallback: string) => string;
  onClose: () => void;
  onAttached: () => void;
}) {
  const library = useQuery({
    queryKey: ['room-skill-library', scope],
    queryFn: () => host.library(),
    staleTime: 0,
  });
  const [query, setQuery] = useState('');
  const [picked, setPicked] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [done, setDone] = useState<Set<string>>(new Set());
  const [error, setError] = useState<string | null>(null);
  const choices = (library.data ?? []).filter((choice) => !done.has(choice.id));
  const grouped = groupRoomSkillChoices(choices, attached, query);
  const unattached = groupRoomSkillChoices(choices, attached, '');
  // Only what can still go on counts as picked: one that has since become
  // blocked (a skill of its name landed on the room) has no box to clear.
  const selectable = new Set([...unattached.ready, ...unattached.caveat].map((c) => c.id));
  const live = picked.filter((id) => selectable.has(id));
  const pickedChoices = choices.filter((choice) => live.includes(choice.id));
  const notices = roomSkillAttachNotices(
    pickedChoices,
    roomAgentsNeedingUpdate(attached),
    host.vocabulary
  );
  const sharingOn = (library.data ?? []).some((choice) => !choice.mine);

  // Two of one name can't both go on a room: picking one unpicks the other.
  const slugOf = (id: string) => choices.find((choice) => choice.id === id)?.slug;
  const toggle = (id: string, on: boolean) =>
    setPicked((current) =>
      on
        ? [...current.filter((each) => slugOf(each) !== slugOf(id)), id]
        : current.filter((each) => each !== id)
    );

  async function save() {
    setSaving(true);
    setError(null);
    const left = [...live];
    try {
      for (const id of live) {
        const choice = choices.find((each) => each.id === id);
        try {
          await host.attach(id);
        } catch (cause) {
          setError(describe(cause, `Could not attach ${choice?.title ?? 'the skill'}.`));
          return;
        }
        left.shift();
        setDone((current) => new Set(current).add(id));
        onAttached();
      }
      onClose();
    } finally {
      setPicked(left);
      setSaving(false);
    }
  }

  const row = (choice: RoomSkillChoice, reason: string | null = null) => (
    <label
      key={choice.id}
      aria-disabled={reason !== null || undefined}
      className={cn(
        'flex items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm',
        reason === null ? 'cursor-pointer hover:bg-background-1' : 'cursor-default opacity-55'
      )}
    >
      {reason === null ? (
        <Checkbox
          checked={live.includes(choice.id)}
          disabled={saving}
          onCheckedChange={(on) => toggle(choice.id, on === true)}
        />
      ) : (
        <span className="size-4 shrink-0" />
      )}
      {choice.mine && !choice.shared ? (
        <Lock className="size-4 shrink-0 text-foreground-muted" />
      ) : (
        <Sparkles className="size-4 shrink-0 text-foreground-muted" />
      )}
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="flex items-center gap-1.5 truncate text-foreground">
          {choice.title}
          <SlugPill slug={choice.slug} />
        </span>
        <span className="truncate text-xs text-foreground-muted" title={reason ?? undefined}>
          {reason ?? roomSkillChoiceDetail(choice, updatedOn(choice.updatedAt))}
        </span>
      </span>
    </label>
  );

  const heading = (children: ReactNode, amber = false) => (
    <div className="flex items-center gap-1.5 px-2.5 pt-2 pb-1 text-[11.5px] text-foreground-muted">
      {amber && <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-amber-500" />}
      <span>{children}</span>
    </div>
  );

  let body: ReactNode;
  if (library.isPending) {
    body = <p className="px-2.5 py-2 text-sm text-foreground-muted">Loading skills…</p>;
  } else if (library.isError) {
    body = (
      <div className="flex items-center gap-2 px-2.5 py-2">
        <p className="text-sm text-destructive">
          {describe(library.error, 'Could not load skills.')}
        </p>
        <Button variant="outline" size="sm" onClick={() => void library.refetch()}>
          Try again
        </Button>
      </div>
    );
  } else if (
    grouped.ready.length === 0 &&
    grouped.caveat.length === 0 &&
    grouped.blocked.length === 0
  ) {
    body = (
      <p className="px-2.5 py-2 text-sm text-foreground-muted">
        {(library.data ?? []).length === 0
          ? 'No skills to attach yet.'
          : query.trim() !== '' &&
              unattached.ready.length + unattached.caveat.length + unattached.blocked.length > 0
            ? `No skills match “${query.trim()}”.`
            : 'Every skill you can use is already attached to this room.'}
      </p>
    );
  } else {
    body = (
      <>
        {grouped.ready.map((choice) => row(choice))}
        {grouped.caveat.length > 0 && (
          <>
            {heading('Private or includes scripts · review before attaching', true)}
            {grouped.caveat.map((choice) => row(choice))}
          </>
        )}
        {grouped.blocked.length > 0 && (
          <>
            {heading("Can't attach")}
            {grouped.blocked.map(({ choice, reason }) => row(choice, reason))}
          </>
        )}
      </>
    );
  }

  return (
    <Dialog open onOpenChange={(open) => !open && !saving && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Attach skills to #{roomName.replace(/^#/, '')}</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="flex flex-col gap-2.5 pt-0">
          <DialogDescription>
            Skills are sent to agents in this room when their session is idle.
          </DialogDescription>
          <div className="flex items-baseline justify-between gap-2">
            <label htmlFor="room-skill-search" className="text-xs font-medium text-foreground">
              Skills
            </label>
            {live.length > 0 && (
              <span className="text-xs text-foreground-muted">{live.length} selected</span>
            )}
          </div>
          <div className="relative">
            <Search className="absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-foreground-muted" />
            <Input
              id="room-skill-search"
              autoFocus
              className="pl-8"
              placeholder={
                sharingOn
                  ? 'Search your skills and workspace-shared skills…'
                  : 'Search your Library skills…'
              }
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </div>
          <div
            role="group"
            aria-label="Skills you can attach"
            className="max-h-60 overflow-y-auto rounded-md border border-border p-1"
          >
            {body}
          </div>
          {notices.length > 0 && (
            <div
              role="status"
              className="flex flex-col gap-1 rounded-lg border border-amber-300/80 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-900 dark:border-amber-700/60 dark:bg-amber-950/40 dark:text-amber-200"
            >
              {notices.map((notice) => (
                <div key={notice} className="flex items-baseline gap-2">
                  <span
                    aria-hidden
                    className="size-1.5 shrink-0 -translate-y-px rounded-full bg-amber-500"
                  />
                  <span>{notice}</span>
                </div>
              ))}
            </div>
          )}
          {error !== null && (
            <p
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive"
            >
              {error}
            </p>
          )}
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" disabled={saving} onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={live.length === 0 || saving} onClick={() => void save()}>
            {saving ? 'Attaching…' : live.length > 0 ? `Attach (${live.length})` : 'Attach'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
