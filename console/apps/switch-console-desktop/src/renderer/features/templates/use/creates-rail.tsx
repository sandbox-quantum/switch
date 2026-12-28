import { SegmentedControl } from '@switch-console/chat-ui/primitives/segmented-control';
import { Switch } from '@switch-console/chat-ui/primitives/switch';
import {
  hasPlaceholder,
  interpolate,
  type Values,
} from '@switch-console/switch-client/model/template-params';
import { Check, ChevronRight, DoorOpen, Loader2, TriangleAlert } from 'lucide-react';
import { useState } from 'react';
import type { ParsedAgentEntry } from '@main/core/agent-templates/template-document';
import type { TemplateRoom } from '@main/core/room-templates/controller';
import { AgentField, type EntityLists } from '@renderer/features/room-templates/entity-fields';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { AgentAvatar } from '@renderer/lib/components/agent-avatar';
import { cn } from '@renderer/utils/utils';
import type { AgentReach } from './agent-permissions';
import type { ConnectionState } from './managed-run';

export type SlotStatus = 'idle' | 'creating' | 'created' | 'failed';

/**
 * One agent entry of the template and the choices made for it on the Use
 * page: create it or, when the template allows it, use an existing agent;
 * whether to clone its repository; and how far creation got.
 */
export type AgentSlot = {
  entry: ParsedAgentEntry;
  /** `existing` only for an entry whose template sets `allow_existing: true`. */
  mode: 'new' | 'existing';
  /** The existing agent's name, when `mode` is `existing`. */
  existingName: string;
  cloneRepo: boolean;
  status: SlotStatus;
  error: string | null;
  /** Null until the agent is created, then the name it was created under. */
  createdName: string | null;
  createdSwitchAgentId: string | null;
  /** The call in progress, or the one that failed, while the agent is being created. */
  step: SlotStep | null;
  /** Why the repository could not be cloned. The run carries on without the clone. */
  cloneWarning: string | null;
};

/** The calls that make one agent: its directory (and clone), the agent, who may address it. */
export type SlotStep = 'prepare' | 'create' | 'policy';

export function newSlot(entry: ParsedAgentEntry): AgentSlot {
  return {
    entry,
    mode: 'new',
    existingName: '',
    cloneRepo: true,
    status: 'idle',
    error: null,
    createdName: null,
    createdSwitchAgentId: null,
    step: null,
    cloneWarning: null,
  };
}

function StatusLine({ slot }: { slot: AgentSlot }) {
  if (slot.status === 'creating')
    return (
      <span className="flex items-center gap-1 text-[11px] text-foreground-muted">
        <Loader2 className="size-3 animate-spin" /> Creating…
      </span>
    );
  if (slot.status === 'created')
    return (
      <span className="flex items-center gap-1 text-[11px] text-emerald-700 dark:text-emerald-400">
        <Check className="size-3" /> Created
      </span>
    );
  if (slot.status === 'failed')
    return (
      <span className="flex items-center gap-1 text-[11px] text-destructive">
        <TriangleAlert className="size-3" /> Failed
      </span>
    );
  return null;
}

function Card({ children, className }: { children: React.ReactNode; className?: string }) {
  return (
    <div className={cn('rounded-[10px] border border-border bg-background p-3', className)}>
      {children}
    </div>
  );
}

export function RoomCard({
  room,
  values,
  renames,
  bridgeName,
  creatorIdentity,
  status,
  toggle,
}: {
  room: TemplateRoom;
  values: Values;
  /** Agent name as written in the template → the name the agent will have. */
  renames: Record<string, string>;
  bridgeName: string | null;
  creatorIdentity: string | null;
  status: SlotStatus;
  /** For an agent template, whether to create the room. Null hides the toggle: the room is not optional, or creation has started. */
  toggle: { checked: boolean; onChange: (checked: boolean) => void } | null;
}) {
  const fill = (s: string) =>
    interpolate(renames[s] ?? s, { ...values, $creator: creatorIdentity ?? 'you' });
  const name = room.name ? fill(room.name) : 'Unnamed room';
  const members = [...room.agents, ...room.users].map(fill);
  const note =
    room.description?.trim() ||
    (members.length > 0 ? `With ${members.join(', ')}` : 'A room with nobody in it yet');
  return (
    <Card>
      <div className="flex items-center gap-3">
        <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-background-2 text-foreground-muted">
          <DoorOpen className="size-3.5" />
        </span>
        <div className="min-w-0 flex-1">
          <div
            className={cn(
              'truncate font-mono text-[13px] font-medium',
              hasPlaceholder(name) ? 'text-foreground-passive' : 'text-foreground'
            )}
          >
            {name}
          </div>
          <div className="mt-0.5 text-xs leading-snug text-foreground-muted">
            {fill(note)}
            {bridgeName ? ` · on ${bridgeName}` : ''}
          </div>
        </div>
        <span className="shrink-0 text-[11px] text-foreground-passive">Room</span>
      </div>
      {toggle && (
        <label className="mt-3 flex w-max cursor-pointer items-center gap-2 border-t border-border pt-3 text-xs text-foreground-muted">
          <Switch size="sm" checked={toggle.checked} onCheckedChange={toggle.onChange} />
          {toggle.checked
            ? 'Create this room and start the agent in it'
            : 'Agent only; add it to a room later'}
        </label>
      )}
      {status !== 'idle' && (
        <div className="mt-2">
          <StatusLine slot={{ status } as AgentSlot} />
        </div>
      )}
    </Card>
  );
}

/** What runs a new agent, where, and in which folder, as the inputs resolve them. */
export type SlotRuntime = {
  provider: string | null;
  location: string | null;
  directory: string | null;
  /** The model, when the template names one. */
  model: string | null;
  /** The deployer's connections it is granted, and whether each is ready to grant. */
  connections: ConnectionState[];
  /** A managed agent on one of the deployer's machines, rather than one this Console runs. */
  managed: boolean;
  /** Whether it runs every tool without asking; null when the template says so in a form Switch Console cannot read. */
  bypass: boolean | null;
  /** Who may talk to it, a room named by what the deployer will see it called. */
  reach: AgentReach;
  /** Its instructions, the inputs filled in. */
  instructions: string;
};

/** How a reach reads. */
export function reachText(reach: AgentReach): string {
  switch (reach.kind) {
    case 'owner':
      return 'Only you';
    case 'owner-agents':
      return 'You and your agents';
    case 'anyone':
      return 'Anyone in the workspace';
    case 'rooms':
      return `Anyone in ${reach.rooms.join(', ')}`;
    case 'unknown':
      return 'Set in a form Switch Console cannot read';
  }
}

/** Whether a reach lets in people the deployer has not chosen: anyone at all, or nobody can tell. */
export function reachIsOpen(reach: AgentReach): boolean {
  return reach.kind === 'anyone' || reach.kind === 'unknown';
}

/** How a bypass setting reads. */
function bypassText(bypass: boolean | null): string {
  if (bypass === false) return 'Asks before risky actions';
  if (bypass === true) return 'Bypass: runs every command without asking';
  return 'Set in a form Switch Console cannot read; it may run every command without asking';
}

/** A row that says what the agent will be allowed to do, red when it lets more in. */
function PermissionRow({ label, value, risky }: { label: string; value: string; risky: boolean }) {
  return (
    <div className="flex items-baseline gap-3 text-xs">
      <span className="w-[72px] shrink-0 text-foreground-passive">{label}</span>
      <span
        className={cn(
          'flex min-w-0 flex-1 items-baseline gap-1.5',
          risky ? 'font-medium text-destructive' : 'text-foreground-muted'
        )}
      >
        {risky && <TriangleAlert className="size-3 shrink-0 translate-y-[1px]" />}
        {value}
      </span>
    </div>
  );
}

/** The instructions the agent is created with, open unless there are none. */
function InstructionsRow({ instructions }: { instructions: string }) {
  const empty = instructions.trim() === '';
  const [open, setOpen] = useState(!empty);
  return (
    <div className="flex flex-col gap-1.5 text-xs">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        disabled={empty}
        className="flex w-max cursor-pointer items-center gap-3 text-left disabled:cursor-default"
      >
        <span className="w-[72px] shrink-0 text-foreground-passive">Instructions</span>
        <span className="flex items-center gap-1 text-foreground-muted">
          {empty ? (
            'None'
          ) : (
            <>
              <ChevronRight className={cn('size-3 transition-transform', open && 'rotate-90')} />
              {open ? 'Hide' : 'Show'}
            </>
          )}
        </span>
      </button>
      {open && !empty && (
        <div className="max-h-48 overflow-auto rounded-md border border-border bg-background-1 px-2.5 py-2 leading-relaxed whitespace-pre-wrap text-foreground-muted">
          {instructions}
        </div>
      )}
    </div>
  );
}

function RuntimeRow({ label, value }: { label: string; value: string | null }) {
  return (
    <div className="flex items-baseline gap-3 text-xs">
      <span className="w-[72px] shrink-0 text-foreground-passive">{label}</span>
      <span
        className={cn(
          'min-w-0 flex-1 truncate font-mono',
          value === null ? 'text-amber-600 dark:text-amber-400' : 'text-foreground-muted'
        )}
      >
        {value ?? 'Not set by the template'}
      </span>
    </div>
  );
}

export function AgentSlotCard({
  slot,
  wantedName,
  runtime,
  onChange,
  lists,
  busy,
  children,
}: {
  slot: AgentSlot;
  /** The name the agent is created under, as far as the inputs resolve it. */
  wantedName: string;
  /** What a new agent runs with. Null for an existing agent. */
  runtime: SlotRuntime | null;
  onChange: (next: AgentSlot) => void;
  lists: EntityLists;
  busy: boolean;
  /** Notices about the machine it runs on. */
  children?: React.ReactNode;
}) {
  const existing = slot.mode === 'existing';
  const existingName = slot.existingName;
  const unresolved = hasPlaceholder(wantedName) || wantedName === '';
  const shownName = existing ? existingName || 'Pick an agent' : (slot.createdName ?? wantedName);
  const serverId =
    lists.workspaceId === null ? null : workspacesStore.serverIdFor(lists.workspaceId);
  return (
    <Card className={cn(slot.status === 'failed' && 'border-destructive/50')}>
      <div className="flex items-center gap-3">
        <AgentAvatar
          agentId={null}
          name={shownName || 'agent'}
          iconUrl={null}
          serverId={serverId}
          size={28}
        />
        <div className="min-w-0 flex-1">
          <div
            className={cn(
              'truncate font-mono text-[13px] font-medium',
              (existing ? existingName === '' : unresolved)
                ? 'text-foreground-passive'
                : 'text-foreground'
            )}
          >
            {shownName || 'Named by an input'}
          </div>
          <div className="mt-0.5 truncate text-xs leading-snug text-foreground-muted">
            {slot.entry.description || 'An agent with its own instructions'}
          </div>
        </div>
        <span className="shrink-0 text-[11px] text-foreground-passive">
          {existing ? 'Existing agent' : 'Agent'}
        </span>
      </div>

      {/* Offered only when the template allows it. An agent that exists can no
          longer change how it is made, even when a later step for it failed. */}
      {slot.entry.allowExisting &&
        (slot.status === 'idle' || slot.status === 'failed') &&
        slot.createdName === null && (
          <div className="mt-3 flex flex-col gap-2.5 border-t border-border pt-3">
            <SegmentedControl
              value={slot.mode}
              onChange={(mode) => onChange({ ...slot, mode })}
              options={[
                { value: 'new', label: 'New agent' },
                { value: 'existing', label: 'Existing agent' },
              ]}
              ariaLabel={`How to fill ${wantedName || 'this agent'}`}
              className="w-max"
            />
            {existing && (
              <AgentField
                value={slot.existingName}
                onChange={(name) => onChange({ ...slot, existingName: name })}
                lists={lists}
              />
            )}
          </div>
        )}

      {runtime && (
        <div className="mt-3 flex flex-col gap-1.5 border-t border-border pt-3">
          <RuntimeRow label="Provider" value={runtime.provider} />
          <RuntimeRow label={runtime.managed ? 'Machine' : 'Runs on'} value={runtime.location} />
          <RuntimeRow label="Directory" value={runtime.directory} />
          {runtime.model && <RuntimeRow label="Model" value={runtime.model} />}
          <PermissionRow
            label="Permissions"
            value={bypassText(runtime.bypass)}
            risky={runtime.bypass !== false}
          />
          <PermissionRow
            label="Talks to"
            value={reachText(runtime.reach)}
            risky={reachIsOpen(runtime.reach)}
          />
          <InstructionsRow instructions={runtime.instructions} />
          {runtime.connections.length > 0 && (
            <div className="flex items-baseline gap-3 text-xs">
              <span className="w-[72px] shrink-0 text-foreground-passive">Connections</span>
              <ul className="flex min-w-0 flex-1 flex-col gap-1">
                {runtime.connections.map((c) => (
                  <li key={c.service} className="flex min-w-0 flex-col">
                    <span className="flex items-center gap-1.5">
                      {c.ready ? (
                        <Check className="size-3 text-emerald-700 dark:text-emerald-400" />
                      ) : (
                        <TriangleAlert className="size-3 text-amber-600 dark:text-amber-400" />
                      )}
                      <span className="text-foreground-muted">{c.name}</span>
                      {c.repos.length > 0 && (
                        <span className="truncate font-mono text-foreground-passive">
                          {c.repos.join(', ')}
                        </span>
                      )}
                    </span>
                    {c.note && <span className="text-amber-600 dark:text-amber-400">{c.note}</span>}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {!runtime.managed && slot.entry.repoUrl && slot.createdName === null && (
            <label className="mt-1 flex w-max cursor-pointer items-center gap-2 text-xs text-foreground-muted">
              <Switch
                size="sm"
                checked={slot.cloneRepo}
                disabled={busy}
                onCheckedChange={(cloneRepo) => onChange({ ...slot, cloneRepo })}
              />
              Clone {slot.entry.repoUrl.replace(/^https?:\/\//, '')} into it
            </label>
          )}
          {children}
        </div>
      )}
      {slot.status !== 'idle' && (
        <div className="mt-2 flex flex-col gap-1">
          <StatusLine slot={slot} />
          {slot.error && <p className="text-xs text-destructive">{slot.error}</p>}
        </div>
      )}
    </Card>
  );
}

/** The template document with the inputs filled in, one line per row, with the changed lines highlighted. */
export function ResolvedDocument({
  yamlText,
  values,
  renames,
}: {
  yamlText: string;
  values: Values;
  renames: Record<string, string>;
}) {
  const [open, setOpen] = useState(false);
  const renamed = Object.entries(renames).reduce(
    (text, [from, to]) => text.split(from).join(to),
    yamlText
  );
  const lines = renamed.replace(/\n$/, '').split('\n');
  return (
    <div className="flex flex-col gap-2.5">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex w-max cursor-pointer items-center gap-2 text-[12.5px] font-medium text-foreground-muted hover:text-foreground"
      >
        <ChevronRight
          className={cn(
            'size-3.5 text-foreground-passive transition-transform',
            open && 'rotate-90'
          )}
        />
        {open ? 'Hide the resolved document' : 'Show the resolved document'}
      </button>
      {open && (
        <div className="overflow-x-auto rounded-[10px] border border-border bg-background p-3 font-mono text-xs leading-relaxed">
          {lines.map((line, i) => {
            const filled = interpolate(line, values);
            const changed = filled !== line;
            return (
              <div
                key={i}
                className={cn(
                  'flex gap-3 rounded-sm whitespace-pre-wrap',
                  changed && 'bg-[var(--sel-soft)]'
                )}
              >
                <span className="w-5 shrink-0 text-right text-foreground-passive opacity-60">
                  {i + 1}
                </span>
                <span
                  className={cn(
                    'min-w-0 flex-1',
                    hasPlaceholder(filled) ? 'text-foreground-passive' : 'text-foreground'
                  )}
                >
                  {filled}
                </span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
