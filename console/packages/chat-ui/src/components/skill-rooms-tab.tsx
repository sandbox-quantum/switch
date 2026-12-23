import type { SkillRoom, SkillRoomCandidate } from '@switch-console/switch-client/contracts/skills';
import { useQuery } from '@tanstack/react-query';
import { Hash, Loader2, Plus, Search, X } from 'lucide-react';
import { type ReactNode, useRef, useState } from 'react';
import { cn } from '../model/cn';
import { ROOM_SKILL_LIMIT } from '../model/room-skills';
import { listedNames, type SkillAttachVocabulary } from '../model/skill-attach-picker';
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
import { Input } from '../primitives/input';

/** What the skill page's Rooms tab reaches Switch with, for one skill. */
export type SkillRoomsHost = {
  /** The rooms the viewer may put the skill on, with what would stop each. */
  candidates: () => Promise<SkillRoomCandidate[]>;
  attach: (roomId: string) => Promise<void>;
  detach: (roomId: string) => Promise<void>;
  /** Opens the room's Resources tab. */
  openRoom: (roomId: string) => void;
  describe: (cause: unknown, fallback: string) => string;
  /** Scopes the candidates in the query cache: the workspace. */
  scope: string;
  /** The most skills a room may hold, as the server says; 16 where it doesn't. */
  maxSkillsPerRoom?: () => Promise<number>;
};

export type SkillRoomsSkill = {
  id: string;
  title: string;
  slug: string;
  shared: boolean;
  hasScripts: boolean;
};

/** Which rooms an attach is still possible in, of the candidates. */
const attachable = (candidates: readonly SkillRoomCandidate[]) =>
  candidates.filter((room) => !room.already_attached);

function useCandidates(host: SkillRoomsHost, skill: SkillRoomsSkill, enabled: boolean) {
  return useQuery({
    // By slug too: which rooms have a skill of its short name changes with it.
    queryKey: ['skill-room-candidates', host.scope, skill.id, skill.slug],
    queryFn: () => host.candidates(),
    enabled,
    // A failure says so at once, with Retry, rather than after the app's
    // usual retries leave the tab without an Attach button for a while.
    retry: false,
  });
}

/**
 * The skill page's Rooms tab: the rooms it is on that the viewer can see,
 * each flagged where an agent's machine or device needs an update (never
 * which agent), with a remove button where the viewer may take it off. The
 * header's Attach button and the empty state's open the attach dialog, for
 * a viewer who can attach to at least one room.
 */
export function useSkillRoomsTab({
  skill,
  rooms,
  host,
  vocabulary,
  enabled,
  onChanged,
}: {
  skill: SkillRoomsSkill;
  /** Undefined from a server without skills on rooms: no Rooms tab at all. */
  rooms: readonly SkillRoom[] | undefined;
  host: SkillRoomsHost;
  vocabulary: SkillAttachVocabulary;
  /** False for a skill the viewer can't put anywhere (a kept copy): no attach offered. */
  enabled: boolean;
  /** After an attach or a removal: refetch the skill. */
  onChanged: () => void;
}): { count: number; content: ReactNode; action: ReactNode | null } | undefined {
  const candidates = useCandidates(host, skill, enabled && rooms !== undefined);
  const [picking, setPicking] = useState(false);
  const [removing, setRemoving] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The web dashboard keeps this mounted from one skill's page to the next:
  // each skill starts afresh, and an answer for the last one says nothing here.
  const current = useRef(skill.id);
  const [shownFor, setShownFor] = useState(skill.id);
  if (shownFor !== skill.id) {
    setShownFor(skill.id);
    setPicking(false);
    setRemoving(null);
    setError(null);
  }
  current.current = skill.id;
  const limit = useQuery({
    queryKey: ['room-skill-limit', host.scope],
    queryFn: () => host.maxSkillsPerRoom?.() ?? Promise.resolve(ROOM_SKILL_LIMIT),
    staleTime: 60_000,
    enabled: rooms !== undefined,
  });
  const max = limit.data ?? ROOM_SKILL_LIMIT;
  const canAttach = enabled && attachable(candidates.data ?? []).length > 0;

  async function remove(room: SkillRoom) {
    const forSkill = skill.id;
    setRemoving(room.id);
    setError(null);
    try {
      await host.detach(room.id);
      if (current.current !== forSkill) return;
      onChanged();
      void candidates.refetch();
    } catch (cause) {
      if (current.current !== forSkill) return;
      setError(host.describe(cause, `Could not remove it from #${room.name}.`));
    } finally {
      if (current.current === forSkill) setRemoving(null);
    }
  }

  // No rooms tab from a server without skills on rooms, nor for a skill that
  // can never go on one (a kept copy, or one hidden while sharing is off).
  if (rooms === undefined || (!enabled && rooms.length === 0)) return undefined;
  const waiting = rooms.filter((room) => room.needs_update).map((room) => `#${room.name}`);
  const content = (
    <div className="flex flex-col gap-2">
      {!skill.shared && rooms.length > 0 && (
        <p className="m-0 text-xs text-foreground-muted">
          Private skill — sent only to your own agents in these rooms.
        </p>
      )}
      {error && (
        <p role="alert" className="m-0 text-xs text-destructive">
          {error}
        </p>
      )}
      {candidates.isError && (
        <div role="alert" className="flex items-center gap-2">
          <p className="m-0 text-xs text-destructive">
            {host.describe(candidates.error, 'Could not load the rooms you can attach it to.')}
          </p>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void candidates.refetch()}
          >
            Retry
          </Button>
        </div>
      )}
      {rooms.length === 0 ? (
        <div className="flex flex-col items-center gap-2.5 rounded-lg border border-dashed border-border px-3.5 py-4 text-center text-[13px] text-foreground-muted">
          <p className="m-0">No rooms have this skill yet.</p>
          {canAttach && (
            <Button type="button" size="sm" onClick={() => setPicking(true)}>
              <Plus className="size-3.5" />
              Attach to rooms…
            </Button>
          )}
        </div>
      ) : (
        <ul className="m-0 flex max-h-72 list-none flex-col gap-0.5 overflow-y-auto p-0">
          {rooms.map((room) => (
            <li
              key={room.id}
              className="group flex items-center gap-2.5 rounded-lg px-1.5 py-1.5 transition-colors hover:bg-[var(--sel-soft)]"
            >
              <span className="relative flex size-7 shrink-0 items-center justify-center rounded-md border border-border bg-[var(--fill)]">
                <Hash className="size-3.5 text-foreground-muted" />
                {room.needs_update && (
                  <span
                    title={`An agent here needs a ${vocabulary} update before it can use room skills`}
                    aria-label="needs an update"
                    className="absolute -right-0.5 -bottom-0.5 size-2.5 rounded-full border-2 border-background bg-amber-500"
                  />
                )}
              </span>
              <span className="flex min-w-0 flex-1 flex-col">
                <button
                  type="button"
                  className="cursor-pointer truncate text-left text-[13.5px] text-foreground hover:underline"
                  onClick={() => host.openRoom(room.id)}
                >
                  #{room.name}
                </button>
                <span className="truncate text-xs text-foreground-muted">
                  {[
                    room.bridge,
                    `${room.agents_count} ${room.agents_count === 1 ? 'agent' : 'agents'}`,
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </span>
              </span>
              {room.can_detach && (
                <button
                  type="button"
                  aria-label={`Remove from #${room.name}`}
                  title={`Remove from #${room.name}`}
                  disabled={removing !== null}
                  onClick={() => void remove(room)}
                  className="flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-foreground-muted opacity-60 transition-opacity group-hover:opacity-100 hover:bg-[var(--fill)] hover:text-foreground disabled:cursor-wait disabled:opacity-40"
                >
                  {removing === room.id ? (
                    <Loader2 className="size-3.5 animate-spin" />
                  ) : (
                    <X className="size-3.5" />
                  )}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {waiting.length > 0 && (
        <div
          role="status"
          className="flex items-baseline gap-2 rounded-lg border border-amber-300/80 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-900 dark:border-amber-700/60 dark:bg-amber-950/40 dark:text-amber-200"
        >
          <span
            aria-hidden
            className="size-1.5 shrink-0 -translate-y-px rounded-full bg-amber-500"
          />
          <span>
            {waiting.length === 1
              ? `An agent in ${waiting[0]} needs a ${vocabulary} update before it can use room skills.`
              : `Agents in ${listedNames(waiting)} need a ${vocabulary} update before they can use room skills.`}
          </span>
        </div>
      )}
      {picking && (
        <AttachSkillToRoomsDialog
          skill={skill}
          limit={max}
          candidates={candidates.data ?? []}
          host={host}
          onClose={() => setPicking(false)}
          onAttached={() => {
            onChanged();
            void candidates.refetch();
          }}
        />
      )}
    </div>
  );
  return {
    count: rooms.length,
    content,
    action:
      canAttach && rooms.length > 0 ? (
        <Button type="button" variant="outline" size="sm" onClick={() => setPicking(true)}>
          <Plus className="size-3.5" />
          Attach
        </Button>
      ) : null,
  };
}

/** Why a room can't take the skill, or null when it can. */
function blockReason(room: SkillRoomCandidate, slug: string, limit: number): string | null {
  if (room.at_skill_limit) return `Room already has ${limit} skills (maximum)`;
  if (room.has_same_slug) return `Room already has a skill named ${slug}`;
  return null;
}

/**
 * Pick rooms to put the skill on, as a list with a box per room; rooms that
 * can't take it are listed greyed out with why. Attaches one at a time; a
 * refusal leaves the rest picked and the dialog open.
 */
function AttachSkillToRoomsDialog({
  skill,
  limit,
  candidates,
  host,
  onClose,
  onAttached,
}: {
  skill: SkillRoomsSkill;
  limit: number;
  candidates: readonly SkillRoomCandidate[];
  host: SkillRoomsHost;
  onClose: () => void;
  onAttached: () => void;
}) {
  const [query, setQuery] = useState('');
  const [picked, setPicked] = useState<string[]>([]);
  const [done, setDone] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const needle = query.trim().toLowerCase();
  const open = attachable(candidates).filter((room) => !done.has(room.id));
  const shown = open.filter(
    (room) => needle === '' || `${room.name}\n${room.bridge ?? ''}`.toLowerCase().includes(needle)
  );
  const ready = shown.filter((room) => blockReason(room, skill.slug, limit) === null);
  const blocked = shown.filter((room) => blockReason(room, skill.slug, limit) !== null);
  // Only a room it can still go on counts as picked: one that has since
  // filled up, or taken a skill of its name, has no box to clear.
  const live = picked.filter((id) =>
    open.some((room) => room.id === id && blockReason(room, skill.slug, limit) === null)
  );

  const toggle = (id: string, on: boolean) =>
    setPicked((current) => (on ? [...current, id] : current.filter((each) => each !== id)));

  async function save() {
    setSaving(true);
    setError(null);
    const left = [...live];
    try {
      for (const id of live) {
        try {
          await host.attach(id);
        } catch (cause) {
          const name = candidates.find((room) => room.id === id)?.name ?? 'the room';
          setError(host.describe(cause, `Could not attach it to #${name}.`));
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

  const row = (room: SkillRoomCandidate, reason: string | null) => (
    <label
      key={room.id}
      aria-disabled={reason !== null || undefined}
      className={cn(
        'flex items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm',
        reason === null ? 'cursor-pointer hover:bg-background-1' : 'cursor-default opacity-55'
      )}
    >
      {reason === null ? (
        <Checkbox
          checked={live.includes(room.id)}
          disabled={saving}
          onCheckedChange={(on) => toggle(room.id, on === true)}
        />
      ) : (
        <span className="size-4 shrink-0" />
      )}
      <Hash className="size-4 shrink-0 text-foreground-muted" />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-foreground">#{room.name}</span>
        {(reason ?? room.bridge) && (
          <span className="truncate text-xs text-foreground-muted" title={reason ?? undefined}>
            {reason ?? room.bridge}
          </span>
        )}
      </span>
    </label>
  );

  let body: ReactNode;
  if (open.length === 0) {
    body = (
      <p className="px-2.5 py-2 text-sm text-foreground-muted">
        Every room you can attach to already has this skill.
      </p>
    );
  } else if (shown.length === 0) {
    body = (
      <p className="px-2.5 py-2 text-sm text-foreground-muted">No rooms match “{query.trim()}”.</p>
    );
  } else {
    body = (
      <>
        {ready.map((room) => row(room, null))}
        {blocked.length > 0 && (
          <>
            <div className="px-2.5 pt-2 pb-1 text-[11.5px] text-foreground-muted">
              Can&apos;t attach
            </div>
            {blocked.map((room) => row(room, blockReason(room, skill.slug, limit)))}
          </>
        )}
      </>
    );
  }

  return (
    <Dialog open onOpenChange={(next) => !next && !saving && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Attach “{skill.title}” to rooms</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="flex flex-col gap-2.5 pt-0">
          <DialogDescription>
            {skill.shared
              ? `${skill.hasScripts ? 'Includes scripts. ' : ''}Sent to agents in the chosen rooms when their session is idle.`
              : 'Private skill — sent only to your own agents in the chosen rooms.'}
          </DialogDescription>
          <div className="flex items-baseline justify-between gap-2">
            <label htmlFor="skill-room-search" className="text-xs font-medium text-foreground">
              Rooms
            </label>
            {live.length > 0 && (
              <span className="text-xs text-foreground-muted">{live.length} selected</span>
            )}
          </div>
          <div className="relative">
            <Search className="absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-foreground-muted" />
            <Input
              id="skill-room-search"
              autoFocus
              className="pl-8"
              placeholder="Search rooms…"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </div>
          <div
            role="group"
            aria-label="Rooms you can attach to"
            className="max-h-60 overflow-y-auto rounded-md border border-border p-1"
          >
            {body}
          </div>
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
