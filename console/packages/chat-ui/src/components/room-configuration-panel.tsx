import type {
  RoomPermissions,
  RoomSettingsRoom,
} from '@switch-console/switch-client/contracts/room-settings';
import { Archive, FileText, Lock } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type { RoomSettingsHost } from '../contracts/room-settings';
import { cn } from '../model/cn';
import { channelOnDeleteSummary } from '../model/room-delete-wording';
import { Button } from '../primitives/button';
import { Input } from '../primitives/input';
import { Textarea } from '../primitives/textarea';
import { RoomAgentSettingsSection } from './room-agent-settings-section';
import { RoomRoutingSection } from './room-routing-section';
import { SchedulesSection } from './room-schedules-section';
import {
  AccessAndGroupFields,
  ArchiveRoomSection,
  RolesSection,
  RoomInfoSection,
} from './room-settings-sections';

/**
 * A group chat's settings. Description and instructions are the room's, shown
 * only to someone who may manage the chat and so may read and write them.
 */
export function ChatConfiguration({
  room,
  readError,
  canManage,
  canSync,
  roomAgents,
  host,
  onLeave,
}: {
  /** The chat's room, once read; null while it is not (or the viewer may not manage it). */
  room: RoomSettingsRoom | null;
  /** Why the room could not be read, already in words; null when it was or was not asked for. */
  readError: string | null;
  canManage: boolean;
  /** Whether the viewer may name the room after its channel. */
  canSync: boolean;
  /** The chat's agents, named and drawn as this app names and draws them. */
  roomAgents: { id: string; name: string; mark: ReactNode }[];
  host: RoomSettingsHost;
  onLeave: () => void;
}) {
  const permissions: RoomPermissions = {
    canWrite: canManage,
    canChangeMembers: canManage,
    canInviteAgents: canManage,
    canAddPeople: canManage,
    canAttach: canManage,
    canRemoveMembers: canManage,
    canManage,
    canArchive: canManage,
    canManageAdmins: false,
    canUnlink: canManage,
  };
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[880px] flex-col gap-8 px-10 py-8">
        {room && (
          <GeneralSection
            key={room.id}
            room={room}
            readOnly={false}
            canSync={canSync}
            host={host}
          />
        )}
        {readError !== null && <p className="text-xs text-foreground-muted">{readError}</p>}
        {room && (
          <>
            {room.agentRoomSettings && (
              <RoomAgentSettingsSection
                settings={room.agentRoomSettings}
                fields={room.agentSettingsFields ?? {}}
                models={room.agentSettingsModels ?? {}}
                agents={roomAgents}
                host={host}
              />
            )}
            <RolesSection room={room} permissions={permissions} host={host} />
            <RoomInfoSection room={room} />
          </>
        )}
        <section className="border-t border-border pt-6">
          <div className="flex items-center justify-between gap-3">
            <div className="space-y-0.5">
              <h3 className="text-sm font-medium text-foreground">Leave room</h3>
              <p className="text-xs text-foreground-muted">
                You stop seeing its messages; someone who manages it can add you back.
              </p>
            </div>
            <Button variant="outline" size="sm" className="shrink-0" onClick={onLeave}>
              Leave room…
            </Button>
          </div>
        </section>
      </div>
    </div>
  );
}

/**
 * A room's settings: what it is for, what it tells agents on arrival, who may
 * see it, its group, routing, roles, schedules, and archiving or deleting it.
 *
 * Written straight back from the server's reply, so the page always shows what
 * was actually stored. Whatever the viewer may not change is shown, not offered.
 */
export function RoomConfiguration({
  room,
  permissions,
  administersWorkspace,
  agentNames,
  roomAgents,
  captureTemplate,
  host,
}: {
  room: RoomSettingsRoom;
  permissions: RoomPermissions;
  /** Whether the viewer administers the room's workspace: putting a room in a group is theirs alone. */
  administersWorkspace: boolean;
  /** The workspace's agents' names, by id. */
  agentNames: Map<string, string>;
  /** The room's agents, named and drawn as this app names and draws them. */
  roomAgents: { id: string; name: string; mark: ReactNode }[];
  /** Starts capturing the room as a template; null where there is no way to. */
  captureTemplate: (() => void) | null;
  host: RoomSettingsHost;
}) {
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[880px] gap-10 px-10 py-8">
        <div className="flex min-w-0 flex-1 flex-col gap-8">
          {captureTemplate && (
            <div className="flex justify-end">
              <Button variant="outline" size="sm" onClick={captureTemplate}>
                <FileText className="size-3.5" />
                Capture as template
              </Button>
            </div>
          )}
          {room.archived && (
            <Notice icon={<Archive className="size-3.5" />}>
              This room is archived, so it is hidden from room lists. Everything in it is kept.
            </Notice>
          )}
          {(!permissions.canWrite ||
            (permissions.canClaimOwnership && Boolean(host.claimOwnership))) && (
            <ReadOnlyNotice
              key={`read-only-${room.id}`}
              ownerName={room.ownerName}
              canClaimOwnership={Boolean(permissions.canClaimOwnership)}
              host={host}
            />
          )}
          {/* Keyed on the room so the drafts below belong to the room on screen:
              switching rooms starts a fresh form rather than carrying half-typed
              text across. */}
          <GeneralSection
            key={room.id}
            room={room}
            readOnly={!permissions.canWrite}
            canSync={permissions.canManage}
            host={host}
          />
          <AccessAndGroupFields
            room={room}
            permissions={permissions}
            administersWorkspace={administersWorkspace}
            host={host}
          />
          {/* Absent from a server that predates one routing mode per room. */}
          {room.routing && (
            <RoomRoutingSection
              routing={room.routing}
              agents={roomAgents}
              canWrite={permissions.canWrite}
              // Its owner's (or the operator's) on a server that predates room admins.
              canChooseTriage={permissions.canManage || room.viewerIsRoomAdmin}
              host={host}
            />
          )}
          {room.agentRoomSettings && (
            <RoomAgentSettingsSection
              settings={room.agentRoomSettings}
              fields={room.agentSettingsFields ?? {}}
              models={room.agentSettingsModels ?? {}}
              agents={roomAgents}
              host={host}
            />
          )}
          <RolesSection room={room} permissions={permissions} host={host} />
          <SchedulesSection
            room={room}
            permissions={permissions}
            agentNames={agentNames}
            host={host}
          />
          <RoomInfoSection room={room} />
          <section
            id="room-settings-archive"
            className="flex flex-col gap-5 border-t border-border pt-6"
          >
            <ArchiveRoomSection room={room} permissions={permissions} host={host} />
            {/* Absent for anyone who may not delete it, rather than shown
                disabled: there is no permission to go and find. */}
            {permissions.canManage && <DeleteRoomSection room={room} host={host} />}
          </section>
        </div>
      </div>
    </div>
  );
}

function Notice({ icon, children }: { icon: ReactNode; children: ReactNode }) {
  return (
    <div className="flex items-center gap-2 rounded-md bg-background-secondary px-3 py-2 text-xs text-foreground-muted">
      {icon}
      <span>{children}</span>
    </div>
  );
}

function ReadOnlyNotice({
  ownerName,
  canClaimOwnership,
  host,
}: {
  ownerName: string | null;
  canClaimOwnership: boolean;
  host: RoomSettingsHost;
}) {
  const [claiming, setClaiming] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (canClaimOwnership && host.claimOwnership) {
    const claim = host.claimOwnership;
    async function handleClaim() {
      setClaiming(true);
      setError(null);
      try {
        await claim();
      } catch (cause) {
        setError(host.describe(cause, 'Could not claim room ownership.'));
      } finally {
        setClaiming(false);
      }
    }
    return (
      <div className="flex flex-col gap-2 rounded-md bg-background-secondary px-3 py-2.5 text-xs text-foreground-muted">
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Lock className="size-3.5 shrink-0" />
            <span>
              This room has no owner. As a workspace admin, you can claim ownership to manage its
              settings.
            </span>
          </div>
          <Button
            variant="outline"
            size="sm"
            className="shrink-0"
            disabled={claiming}
            onClick={() => void handleClaim()}
          >
            {claiming ? 'Claiming…' : 'Claim ownership'}
          </Button>
        </div>
        {error && <p className="text-red-500">{error}</p>}
      </div>
    );
  }

  if (ownerName === null) {
    return (
      <Notice icon={<Lock className="size-3.5" />}>
        This room has no owner. Ask a workspace admin to claim ownership so its settings can be
        changed.
      </Notice>
    );
  }

  return (
    <Notice icon={<Lock className="size-3.5" />}>
      Only {ownerName} or a room admin can change this room’s settings.
    </Notice>
  );
}

/** Deleting the room, last on its page and below a rule. */
function DeleteRoomSection({ room, host }: { room: RoomSettingsRoom; host: RoomSettingsHost }) {
  return (
    <section className="border-t border-border pt-6">
      <div className="flex items-center justify-between gap-3">
        <div className="space-y-0.5">
          <h3 className="text-sm font-medium text-foreground">Delete room</h3>
          <p className="text-xs text-foreground-muted">
            Removes the room and its conversation for everyone in it.
            {room.bridgeType
              ? ` ${channelOnDeleteSummary(host.platformLabel(room.bridgeType), room.channelOnDelete) ?? ''}`
              : ''}
          </p>
        </div>
        <Button
          variant="outline"
          size="sm"
          className="shrink-0 border-red-500/40 text-red-500 hover:bg-red-500/10 hover:text-red-500"
          onClick={() => host.requestDelete(room)}
        >
          Delete room…
        </Button>
      </div>
    </section>
  );
}

/** What the section is doing, once the user has stopped typing in it. */
type SaveState = { phase: 'idle' | 'saving' | 'saved' } | { phase: 'failed'; message: string };

/**
 * Name, description and instructions, written when Save is pressed, in one
 * request, so they are stored together or not at all. The button says which
 * state the section is in: changed and unsaved, writing, written, or refused
 * in the server's own words.
 */
function GeneralSection({
  room,
  readOnly,
  canSync,
  host,
}: {
  room: RoomSettingsRoom;
  /** For someone who may read the room but not change it: the fields show, and do not take edits. */
  readOnly: boolean;
  canSync: boolean;
  host: RoomSettingsHost;
}) {
  const savedName = room.name;
  const savedDescription = room.description;
  const savedInstructions = room.instructions ?? '';
  const [name, setName] = useState(savedName);
  const [description, setDescription] = useState(savedDescription);
  const [instructions, setInstructions] = useState(savedInstructions);
  const [state, setState] = useState<SaveState>({ phase: 'idle' });

  const renamed = name.trim() !== savedName;
  const dirty = renamed || description !== savedDescription || instructions !== savedInstructions;

  async function save() {
    setState({ phase: 'saving' });
    try {
      const updated = await host.updateRoom({
        ...(renamed ? { name: name.trim() } : {}),
        description,
        instructions,
      });
      setName(updated.name);
      setState({ phase: 'saved' });
    } catch (cause) {
      setState({ phase: 'failed', message: host.describe(cause, 'Could not save the change.') });
    }
  }

  return (
    <section id="room-settings-general" className="flex flex-col gap-4">
      <h2 className="text-sm font-semibold text-foreground">General</h2>

      <Field label="Name" hint="What everyone in the room sees it called.">
        <Input
          className="h-9"
          aria-label="Name"
          disabled={readOnly}
          value={name}
          onChange={(e) => {
            setName(e.target.value);
            setState({ phase: 'idle' });
          }}
        />
      </Field>
      <LinkedChannelName
        room={room}
        canSync={canSync}
        host={host}
        onSynced={(updated) => setName(updated.name)}
      />

      <Field
        label="Description"
        hint="Helps other people and agents understand what this room is for."
      >
        <Input
          className="h-9"
          placeholder="What this room is for"
          disabled={readOnly}
          value={description}
          onChange={(e) => {
            setDescription(e.target.value);
            setState({ phase: 'idle' });
          }}
        />
      </Field>

      <Field label="Instructions" hint="Sent to every agent as it joins the room.">
        <Textarea
          rows={4}
          placeholder="Optional guidance shown to agents when they enter the room"
          disabled={readOnly}
          value={instructions}
          onChange={(e) => {
            setInstructions(e.target.value);
            setState({ phase: 'idle' });
          }}
        />
      </Field>

      {/* The status sits beside the button rather than under a field: one
          request covers both, so there is one answer to report. */}
      <div className={cn('flex items-center justify-end gap-3', readOnly && 'hidden')}>
        <SaveStatus state={state} dirty={dirty} />
        <Button
          type="button"
          size="sm"
          disabled={!dirty || name.trim() === '' || state.phase === 'saving'}
          onClick={() => void save()}
        >
          {state.phase === 'saving' ? 'Saving…' : 'Save'}
        </Button>
      </div>
    </section>
  );
}

/**
 * The channel a bridged room is linked to, when it is called something else
 * there, with a way for someone who manages the room to name it after the
 * channel, which it then follows when the channel is renamed.
 */
function LinkedChannelName({
  room,
  canSync,
  host,
  onSynced,
}: {
  room: RoomSettingsRoom;
  canSync: boolean;
  host: RoomSettingsHost;
  onSynced: (updated: RoomSettingsRoom) => void;
}) {
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const channel = room.linkedChannelName;
  if (!channel || channel === room.name || `#${channel}` === room.name) return null;

  async function sync() {
    setSyncing(true);
    setError(null);
    try {
      onSynced(await host.syncRoomName());
    } catch (cause) {
      setError(host.describe(cause, 'Could not name the room after its channel.'));
    } finally {
      setSyncing(false);
    }
  }

  return (
    <div className="-mt-2 flex flex-wrap items-center gap-2 text-xs text-foreground-muted">
      <span>Linked channel: #{channel}</span>
      {canSync && (
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={syncing}
          onClick={() => void sync()}
        >
          {syncing ? 'Renaming…' : 'Use channel name'}
        </Button>
      )}
      {error && (
        <span role="alert" className="text-destructive">
          {error}
        </span>
      )}
    </div>
  );
}

/** Says where the edits stand, so an unsaved change is never silent. */
function SaveStatus({ state, dirty }: { state: SaveState; dirty: boolean }) {
  if (state.phase === 'failed') {
    return <span className="text-xs text-destructive">Not saved — {state.message}</span>;
  }
  if (state.phase === 'saved' && !dirty) {
    return <span className="text-xs text-foreground-muted">Saved.</span>;
  }
  if (dirty) {
    return <span className="text-xs text-foreground-muted">Unsaved changes.</span>;
  }
  return null;
}

function Field({ label, hint, children }: { label: string; hint: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-sm text-foreground-muted">{label}</span>
      {children}
      <span className="text-xs text-foreground-muted">{hint}</span>
    </div>
  );
}

/** A panel's whole-page state: loading, unreadable, or not there. */
export function PanelNotice({
  icon,
  title,
  detail,
  action,
}: {
  icon?: ReactNode;
  title: string;
  detail?: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center">
      {icon && <div className="text-foreground-passive">{icon}</div>}
      <p className="text-sm font-medium text-foreground">{title}</p>
      {detail && <p className="max-w-md text-xs text-foreground-muted">{detail}</p>}
      {action}
    </div>
  );
}
