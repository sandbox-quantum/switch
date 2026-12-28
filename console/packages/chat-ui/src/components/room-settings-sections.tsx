import {
  type RoomAccess,
  roomAccessOf,
  type RoomAgentActivity,
  type RoomPermissions,
  type RoomSettingsRoom,
} from '@switch-console/switch-client/contracts/room-settings';
import { useQuery } from '@tanstack/react-query';
import { Archive, ArchiveRestore, Loader2, Pencil, Plus, Trash2 } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { type RoomSettingsHost } from '../contracts/room-settings';
import { ACCESS_HELPERS, ACCESS_LABELS, ACCESS_ORDER } from '../model/room-access';
import { AbsoluteTime } from '../primitives/absolute-time';
import { Button } from '../primitives/button';
import { Checkbox } from '../primitives/checkbox';
import { Input } from '../primitives/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../primitives/select';
import { Textarea } from '../primitives/textarea';
import { useArchiveRoomConfirm } from './archive-room-confirm';

const NO_GROUP = '__none__';

/** One write's progress, for a control that saves the moment it changes. */
type WriteState = { phase: 'idle' | 'saving' | 'saved' } | { phase: 'failed'; message: string };

function WriteStatus({ state }: { state: WriteState }) {
  if (state.phase === 'saving')
    return <span className="text-xs text-foreground-muted">Saving…</span>;
  if (state.phase === 'saved') return <span className="text-xs text-foreground-muted">Saved.</span>;
  if (state.phase === 'failed')
    return <span className="text-xs text-destructive">Not saved — {state.message}</span>;
  return null;
}

/**
 * Who may see and change the room, and the group it is filed under. Each
 * saves as soon as it is picked: a choice from a list is already a decision,
 * unlike half-typed text, so there is nothing to confirm.
 *
 * Access is the owner's (or the operator's) to change, so for anyone else it
 * is shown as words rather than a control they would only be refused at.
 */
export const AccessAndGroupFields = observer(function AccessAndGroupFields({
  room,
  permissions,
  administersWorkspace,
  host,
}: {
  room: RoomSettingsRoom;
  permissions: RoomPermissions;
  /**
   * Whether the viewer administers the room's workspace. Putting a room in a
   * group is theirs alone, a group being able to decide who may address an
   * agent, and they may file any room they can see: seeing its settings means
   * they can. They take it out by picking "No group"; anyone else needs
   * write access to the room to take it out.
   */
  administersWorkspace: boolean;
  host: RoomSettingsHost;
}) {
  const [accessState, setAccessState] = useState<WriteState>({ phase: 'idle' });
  const [groupState, setGroupState] = useState<WriteState>({ phase: 'idle' });
  const picksGroup = administersWorkspace;
  const groups = useQuery({
    queryKey: ['remote-room-groups', host.scope],
    queryFn: () => host.listGroups(),
    enabled: picksGroup,
  });
  // The server names the room's group; one it does not name is still a group.
  const groupText = room.groupName ?? (room.groupId ? 'A group not in your list' : 'No group');
  const setGroup = (groupId: string | null) =>
    void write(
      setGroupState,
      () => host.setGroup(groupId),
      groupId === null
        ? 'Could not take the room out of its group.'
        : 'Could not change the room’s group.'
    );
  const access = roomAccessOf(room.readVisibility);

  async function write(
    setState: (state: WriteState) => void,
    action: () => Promise<RoomSettingsRoom>,
    fallback: string
  ) {
    setState({ phase: 'saving' });
    try {
      await action();
      setState({ phase: 'saved' });
    } catch (cause) {
      setState({ phase: 'failed', message: host.describe(cause, fallback) });
    }
  }

  return (
    <div className="grid grid-cols-2 gap-4">
      <div className="flex flex-col gap-1.5">
        <span className="text-sm text-foreground-muted">Access</span>
        {permissions.canManage ? (
          <Select
            value={access}
            onValueChange={(next) =>
              next !== access &&
              void write(
                setAccessState,
                () => host.updateRoom({ readVisibility: next as RoomAccess }),
                'Could not change who can see this room.'
              )
            }
          >
            <SelectTrigger className="w-full" aria-label="Access">
              <SelectValue>{ACCESS_LABELS[access]}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {ACCESS_ORDER.map((option) => (
                <SelectItem key={option} value={option}>
                  {ACCESS_LABELS[option]}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ) : (
          <span className="text-sm text-foreground">{ACCESS_LABELS[access]}</span>
        )}
        <span className="text-xs text-foreground-muted">
          {ACCESS_HELPERS[access]}
          {permissions.canManage && room.bridgeId
            ? ' Changing it here leaves the channel as it is.'
            : ''}
        </span>
        {accessState.phase !== 'idle' && <WriteStatus state={accessState} />}
      </div>

      <div className="flex flex-col gap-1.5">
        <span className="text-sm text-foreground-muted">Group</span>
        {picksGroup ? (
          <Select
            value={room.groupId ?? NO_GROUP}
            onValueChange={(next) => {
              const groupId = next === NO_GROUP ? null : (next as string);
              if (groupId === room.groupId) return;
              setGroup(groupId);
            }}
          >
            <SelectTrigger className="w-full" aria-label="Group">
              <SelectValue>{groupText}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={NO_GROUP}>No group</SelectItem>
              {(groups.data ?? []).map((group) => (
                <SelectItem key={group.id} value={group.id}>
                  {group.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ) : (
          <span className="flex min-h-8 items-center gap-2 text-sm text-foreground">
            {groupText}
            {(permissions.canWrite || administersWorkspace) && room.groupId !== null && (
              <Button
                size="xs"
                variant="outline"
                disabled={groupState.phase === 'saving'}
                onClick={() => setGroup(null)}
              >
                Remove from group
              </Button>
            )}
          </span>
        )}
        <span className="min-h-4 text-xs text-foreground-muted">
          {groupState.phase === 'idle' ? (
            groups.isError ? (
              host.describe(groups.error, 'Could not list the groups.')
            ) : permissions.canWrite && !administersWorkspace ? (
              'A workspace admin puts rooms in groups, since a group can decide who may talk to an agent.'
            ) : (
              'Groups organise rooms and can scope who may talk to an agent.'
            )
          ) : (
            <WriteStatus state={groupState} />
          )}
        </span>
      </div>
    </div>
  );
});

const AGENT_ACTIVITY_LABELS: Record<RoomAgentActivity, string> = {
  all: 'Every step',
  status: 'Only that an agent is working',
};

const AGENT_ACTIVITY_HELPERS: Record<RoomAgentActivity, string> = {
  all: 'Everyone in the room sees each tool an agent runs and what it returned.',
  status:
    'People who don’t manage the room see “Working…” with no tool names, tool text or activity buttons, here and on its messaging app. Its owner and room admins still see every step here.',
};

/**
 * How much of its agents' work the room shows people who don't manage it (its
 * `agent_activity`). Saves as soon as it is picked, as Access does; for
 * someone who may not change the room it is shown as words.
 */
export function AgentActivityField({
  current,
  canWrite,
  host,
}: {
  current: RoomAgentActivity;
  canWrite: boolean;
  host: RoomSettingsHost;
}) {
  const [state, setState] = useState<WriteState>({ phase: 'idle' });

  async function choose(next: RoomAgentActivity) {
    setState({ phase: 'saving' });
    try {
      await host.updateRoom({ agentActivity: next });
      setState({ phase: 'saved' });
    } catch (cause) {
      setState({
        phase: 'failed',
        message: host.describe(cause, 'Could not change what the room shows of its agents’ work.'),
      });
    }
  }

  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-sm text-foreground-muted">Agent activity</span>
      {canWrite ? (
        <Select
          value={current}
          onValueChange={(next) => next !== current && void choose(next as RoomAgentActivity)}
        >
          <SelectTrigger className="w-full" aria-label="Agent activity">
            <SelectValue>{AGENT_ACTIVITY_LABELS[current]}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {(['all', 'status'] as const).map((option) => (
              <SelectItem key={option} value={option}>
                {AGENT_ACTIVITY_LABELS[option]}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ) : (
        <span className="text-sm text-foreground">{AGENT_ACTIVITY_LABELS[current]}</span>
      )}
      <span className="text-xs text-foreground-muted">{AGENT_ACTIVITY_HELPERS[current]}</span>
      {state.phase !== 'idle' && <WriteStatus state={state} />}
    </div>
  );
}

/**
 * The room's roles: hats an agent can put on here, each with the instructions
 * it hands whoever takes it. Addressing `@role` reaches whoever holds it.
 */
export const RolesSection = observer(function RolesSection({
  room,
  permissions,
  host,
}: {
  room: Pick<RoomSettingsRoom, 'roles'>;
  permissions: Pick<RoomPermissions, 'canWrite'>;
  host: RoomSettingsHost;
}) {
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function remove(name: string) {
    setError(null);
    try {
      await host.deleteRole(name);
    } catch (cause) {
      setError(`Not deleted — ${host.describe(cause, 'Could not delete the role.')}`);
    }
  }

  return (
    <section id="room-settings-roles" className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-baseline gap-2">
          <h2 className="text-sm font-semibold text-foreground">Roles</h2>
          <span className="text-xs text-foreground-muted">{room.roles.length}</span>
        </div>
        {permissions.canWrite && !adding && (
          <Button variant="outline" size="sm" onClick={() => setAdding(true)}>
            <Plus className="size-3.5" />
            Add role
          </Button>
        )}
      </div>
      <p className="-mt-1 text-xs text-foreground-muted">
        Hats an agent can put on in this room. Mentioning a role reaches whoever holds it.
      </p>

      {adding && (
        <RoleForm
          existing={null}
          takenNames={room.roles.map((role) => role.name)}
          describe={host.describe}
          onCancel={() => setAdding(false)}
          onSave={async (input) => {
            await host.createRole(input);
            setAdding(false);
          }}
        />
      )}
      {error !== null && <p className="text-xs text-destructive">{error}</p>}

      {room.roles.length === 0 && !adding ? (
        <p className="text-sm text-foreground-muted">No roles in this room.</p>
      ) : (
        <div className="divide-y divide-border overflow-hidden rounded-[10px] border border-border">
          {room.roles.map((role) =>
            editing === role.name ? (
              <div key={role.name} className="p-3">
                <RoleForm
                  existing={role}
                  takenNames={[]}
                  describe={host.describe}
                  onCancel={() => setEditing(null)}
                  onSave={async (input) => {
                    await host.updateRole(role.name, {
                      instructions: input.instructions,
                      exclusive: input.exclusive,
                    });
                    setEditing(null);
                  }}
                />
              </div>
            ) : (
              <div key={role.name} className="flex items-start gap-3 px-3.5 py-2.5">
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-foreground">{role.name}</span>
                    <span className="rounded-full bg-background-tertiary px-2 text-[11px] text-foreground-muted">
                      {role.exclusive ? 'one at a time' : 'shared'}
                    </span>
                  </div>
                  <span className="truncate text-xs text-foreground-muted">
                    {role.heldBy.length > 0
                      ? `Held by ${role.heldBy.join(', ')}`
                      : 'Nobody holds it right now'}
                  </span>
                  {role.instructions && (
                    <span className="line-clamp-2 text-xs text-foreground-muted">
                      {role.instructions}
                    </span>
                  )}
                </div>
                {permissions.canWrite && (
                  <div className="flex shrink-0 items-center gap-1">
                    <Button
                      variant="ghost"
                      size="icon-xs"
                      aria-label={`Edit ${role.name}`}
                      title="Edit"
                      onClick={() => setEditing(role.name)}
                    >
                      <Pencil />
                    </Button>
                    <ConfirmIconButton
                      label={`Delete ${role.name}`}
                      onConfirm={() => remove(role.name)}
                    />
                  </div>
                )}
              </div>
            )
          )}
        </div>
      )}
    </section>
  );
});

/** A role's fields, for adding one or editing one; the name is fixed once the role exists. */
function RoleForm({
  existing,
  takenNames,
  describe,
  onCancel,
  onSave,
}: {
  existing: RoomSettingsRoom['roles'][number] | null;
  takenNames: string[];
  describe: RoomSettingsHost['describe'];
  onCancel: () => void;
  onSave: (input: { name: string; instructions: string; exclusive: boolean }) => Promise<void>;
}) {
  const [name, setName] = useState(existing?.name ?? '');
  const [instructions, setInstructions] = useState(existing?.instructions ?? '');
  const [exclusive, setExclusive] = useState(existing?.exclusive ?? false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const trimmed = name.trim();
  const clash = existing === null && takenNames.includes(trimmed);

  async function save() {
    setSaving(true);
    setError(null);
    try {
      await onSave({ name: trimmed, instructions, exclusive });
    } catch (cause) {
      setError(describe(cause, 'Could not save the role.'));
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-2.5 rounded-[10px] border border-border p-3">
      {existing === null && (
        <Input
          className="h-9"
          aria-label="Role name"
          autoFocus
          placeholder="Role name, e.g. reviewer"
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      )}
      <Textarea
        rows={3}
        aria-label="Role instructions"
        placeholder="What an agent holding this role should do"
        value={instructions}
        onChange={(e) => setInstructions(e.target.value)}
      />
      <label className="flex items-center gap-2 text-sm text-foreground">
        <Checkbox checked={exclusive} onCheckedChange={(next) => setExclusive(next === true)} />
        Only one agent can hold it at a time
      </label>
      {existing !== null && (
        <p className="text-xs text-foreground-muted">
          An agent already holding this role keeps the instructions it was given until it takes the
          role again.
        </p>
      )}
      {clash && (
        <p className="text-xs text-destructive">This room already has a role called that.</p>
      )}
      {error !== null && <p className="text-xs text-destructive">Not saved — {error}</p>}
      <div className="flex justify-end gap-2">
        <Button variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          Cancel
        </Button>
        <Button size="sm" disabled={saving || trimmed === '' || clash} onClick={() => void save()}>
          {saving ? 'Saving…' : existing === null ? 'Add role' : 'Save'}
        </Button>
      </div>
    </div>
  );
}

/** A delete that asks once more before it acts: the first click arms it, the second deletes. */
function ConfirmIconButton({
  label,
  onConfirm,
}: {
  label: string;
  onConfirm: () => Promise<void>;
}) {
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  if (armed) {
    return (
      <Button
        variant="outline"
        size="xs"
        className="border-red-500/40 text-red-500 hover:bg-red-500/10 hover:text-red-500"
        disabled={busy}
        // Focus moves here as the trash button goes, so clicking anywhere else disarms it.
        autoFocus
        onBlur={() => !busy && setArmed(false)}
        onClick={async () => {
          setBusy(true);
          await onConfirm();
          setBusy(false);
          setArmed(false);
        }}
      >
        {busy ? <Loader2 className="size-3 animate-spin" /> : 'Delete'}
      </Button>
    );
  }
  return (
    <Button
      variant="ghost"
      size="icon-xs"
      aria-label={label}
      title="Delete"
      onClick={() => setArmed(true)}
    >
      <Trash2 />
    </Button>
  );
}

/** Facts about the room that nobody edits here, for finding it elsewhere. */
export function RoomInfoSection({
  room,
}: {
  room: Pick<
    RoomSettingsRoom,
    | 'createdAt'
    | 'bridgeDisplayName'
    | 'isConsoleChat'
    | 'ownerName'
    | 'linkedChannelName'
    | 'externalChannelId'
    | 'transportRoomId'
  >;
}) {
  const rows: [string, React.ReactNode][] = [
    [
      'Created',
      room.createdAt ? <AbsoluteTime key="created" value={room.createdAt} includeYear /> : '—',
    ],
    [
      'Messaging app',
      room.bridgeDisplayName ?? (room.isConsoleChat ? 'Group chat in Switch Console' : 'None'),
    ],
  ];
  // A room an agent created on its own has no owning person; say nothing rather than "—".
  if (room.ownerName) rows.splice(1, 0, ['Owner', room.ownerName]);
  if (room.linkedChannelName) rows.push(['Channel', `#${room.linkedChannelName}`]);
  if (room.externalChannelId)
    rows.push(['Channel id', <Mono key="c">{room.externalChannelId}</Mono>]);
  if (room.transportRoomId)
    rows.push(['Switch room id', <Mono key="t">{room.transportRoomId}</Mono>]);
  return (
    <section id="room-settings-info" className="flex flex-col gap-3">
      <h2 className="text-sm font-semibold text-foreground">Room info</h2>
      <dl className="grid grid-cols-[140px_1fr] gap-x-4 gap-y-2 text-sm">
        {rows.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-foreground-muted">{label}</dt>
            <dd className="min-w-0 truncate text-foreground">{value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

function Mono({ children }: { children: React.ReactNode }) {
  return <span className="font-mono text-xs select-all">{children}</span>;
}

/**
 * Archiving the room, beside deleting it. Archiving keeps everything and is
 * undone here; while archived, the room drops out of the room lists and its
 * page says so.
 */
export const ArchiveRoomSection = observer(function ArchiveRoomSection({
  room,
  permissions,
  host,
}: {
  room: Pick<RoomSettingsRoom, 'name' | 'archived'>;
  permissions: Pick<RoomPermissions, 'canArchive'>;
  host: Pick<RoomSettingsHost, 'setArchived' | 'describe'>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const confirmArchive = useArchiveRoomConfirm();
  if (!permissions.canArchive) return null;

  async function toggle() {
    setBusy(true);
    setError(null);
    try {
      await host.setArchived(!room.archived);
    } catch (cause) {
      setError(
        host.describe(
          cause,
          room.archived ? 'Could not unarchive the room.' : 'Could not archive the room.'
        )
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex items-center justify-between gap-3">
      <div className="space-y-0.5">
        <h3 className="text-sm font-medium text-foreground">
          {room.archived ? 'Unarchive room' : 'Archive room'}
        </h3>
        <p className="text-xs text-foreground-muted">
          {room.archived
            ? 'Puts the room back in the room lists.'
            : 'Hides the room from room lists, yours and its agents’. Everything else stays as it is: who is in it, its history and its channel. You can unarchive it from Rooms.'}
        </p>
        {error !== null && <p className="text-xs text-destructive">{error}</p>}
      </div>
      <Button
        variant="outline"
        size="sm"
        className="shrink-0"
        disabled={busy}
        onClick={() =>
          room.archived ? void toggle() : confirmArchive.request(room.name, () => void toggle())
        }
      >
        {room.archived ? <ArchiveRestore className="size-3.5" /> : <Archive className="size-3.5" />}
        {busy
          ? room.archived
            ? 'Unarchiving…'
            : 'Archiving…'
          : room.archived
            ? 'Unarchive'
            : 'Archive'}
      </Button>
      {confirmArchive.dialog}
    </div>
  );
});
