import {
  createRoomSettingsClient,
} from "@switch-console/switch-client/client/room-settings-client";
import { confirmLeaveChat } from "@switch-console/chat-ui/components/chat-actions";
import {
  ChatConfiguration,
  PanelNotice,
  RoomConfiguration,
} from "@switch-console/chat-ui/components/room-configuration-panel";
import { RoomResources } from "@switch-console/chat-ui/components/room-resources-panel";
import type { RoomSettingsHost } from "@switch-console/chat-ui/contracts/room-settings";
import type {
  RoomRouting,
  RoomSettingsDetail,
  RoomSettingsRoom,
} from "@switch-console/switch-client/contracts/room-settings";
import type { ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { AgentAvatar, useChatHost } from "@switch-console/chat-ui/host";
import { isConsoleGroupChatSummary } from "@switch-console/chat-ui/model/agent-conversations";
import {
  channelCleanupText,
  channelKeptText,
  channelOnDeleteText,
  isRetirable,
  retireChannelLabel,
} from "@switch-console/chat-ui/model/room-delete-wording";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Checkbox } from "@switch-console/chat-ui/primitives/checkbox";
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@switch-console/chat-ui/primitives/dialog";
import { ChatMarkdown } from "@switch-console/chat-ui/ui/chat-markdown";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, RefreshCw, TriangleAlert } from "lucide-react";
import { observer } from "mobx-react-lite";
import { useState } from "react";
import { useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { agentDirectory } from "../../data/clients";
import { roomsClient, skillsClient } from "../../data/clients";
import { formatSkillApiError } from "../resources/skillFiles";
import { skillOwnerName, skillPath } from "../resources/skillSharing";
import { ROOM_SKILL_LIMIT } from "@switch-console/chat-ui/model/room-skills";
import { ROOMS_LIST_PATH } from "../rooms/roomsListPath";
import { callGateway, webFailures } from "./webChatClient";

const listAgentEntries = () => agentDirectory.listEntries();

export const webRoomSettingsClient = createRoomSettingsClient({ call: callGateway });

const roomSettingsKey = (roomId: string) => ["room-settings", roomId];

function describe(cause: unknown, fallback: string): string {
  return webFailures.describe(cause, fallback).headline;
}

function WebMarkdown({ content }: { content: string }) {
  return <ChatMarkdown breaks={false}>{content}</ChatMarkdown>;
}

/**
 * One room's settings and resources through the gateway's room routes, each
 * answer written back where the room is read, and the room lists and chat
 * list refreshed where the change shows there.
 */
function useWebRoomSettingsHost(
  roomId: string,
  requestDelete: (room: RoomSettingsRoom) => void,
): RoomSettingsHost {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { session, user } = useAuth();
  const chatHost = useChatHost();
  const rooms = useQuery({ queryKey: ["chat-rooms"], queryFn: () => roomsClient.list({ includeArchived: false }) });
  const client = webRoomSettingsClient;
  const store = (room: RoomSettingsDetail, renamed: boolean) => {
    queryClient.setQueryData(roomSettingsKey(roomId), room);
    void queryClient.invalidateQueries({ queryKey: ["chat-rooms"] });
    void queryClient.invalidateQueries({ queryKey: ["chat-room", roomId] });
    void queryClient.invalidateQueries({ queryKey: ["chat-room-roster", roomId] });
    if (renamed) void chatHost.chats.refreshSummaries();
    return room;
  };
  const patch = (changes: Partial<RoomSettingsDetail>) =>
    queryClient.setQueryData<RoomSettingsDetail>(roomSettingsKey(roomId), (current) =>
      current ? { ...current, ...changes } : current,
    );
  const patchRouting = (changes: Partial<RoomRouting>) =>
    queryClient.setQueryData<RoomSettingsDetail>(roomSettingsKey(roomId), (current) =>
      current?.routing ? { ...current, routing: { ...current.routing, ...changes } } : current,
    );
  return {
    scope: session?.tenant?.id ?? "",
    describe,
    updateRoom: async (changes) =>
      store(await client.updateRoom(roomId, changes), changes.name !== undefined),
    syncRoomName: async () => store(await client.syncRoomName(roomId), true),
    claimOwnership: async () => store(await client.claimOwnership(roomId), false),
    setAgentRoomSettings: async (agentId, settings) =>
      store(await client.setAgentRoomSettings(roomId, agentId, settings), false),
    setGroup: async (groupId) => store(await client.setGroup(roomId, groupId), false),
    setArchived: async (archived) => store(await client.setArchived(roomId, archived), true),
    setRouting: async (change) => {
      patchRouting(await client.setRouting(roomId, change));
    },
    setTriageAgent: async (agentId) => {
      patchRouting(await client.setTriageAgent(roomId, agentId));
    },
    createRole: async (role) => {
      patch({ roles: await client.createRole(roomId, role) });
    },
    updateRole: async (name, changes) => {
      patch({ roles: await client.updateRole(roomId, name, changes) });
    },
    deleteRole: async (name) => {
      patch({ roles: await client.deleteRole(roomId, name) });
    },
    listGroups: () => client.listGroups(),
    listSchedules: () => client.listSchedules(roomId),
    createSchedule: (draft) => client.createSchedule(roomId, draft),
    updateSchedule: (scheduleId, draft) => client.updateSchedule(roomId, scheduleId, draft),
    setSchedulePaused: (scheduleId, paused) => client.setSchedulePaused(roomId, scheduleId, paused),
    deleteSchedule: (scheduleId) => client.deleteSchedule(roomId, scheduleId),
    listResources: (kind) => client.listResources(roomId, kind),
    listLibrary: (kind) => client.listLibrary(kind),
    setResourceAttached: (kind, resourceId, attached) =>
      client.setResourceAttached(roomId, kind, resourceId, attached),
    getDocument: (documentId) => client.getDocument(roomId, documentId),
    listLinkedRooms: () => client.listLinkedRooms(roomId),
    addLinkedRoom: (targetRoomId, label) => client.addLinkedRoom(roomId, targetRoomId, label),
    removeLinkedRoom: (targetRoomId) => client.removeLinkedRoom(roomId, targetRoomId),
    linkableRooms: () => rooms.data ?? [],
    openRoom: (target) => navigate(`/chats/rooms/${encodeURIComponent(target)}`),
    openLink: chatHost.openLink,
    openLibraryItem: (kind, itemId) => navigate(`/resources/${kind}/${encodeURIComponent(itemId)}`),
    requestDelete,
    platformLabel: chatHost.bridgePlatformLabel,
    Markdown: WebMarkdown,
    roomSkills: {
      list: () => skillsClient.roomSkills(roomId),
      attach: (skillId) => skillsClient.attachToRoom(roomId, skillId),
      detach: (skillId) => skillsClient.detachFromRoom(roomId, skillId),
      library: async () =>
        (await skillsClient.list("all", true))
          .filter((skill) => !skill.hidden_by_sharing_off)
          .map((skill) => ({
            id: skill.id,
            slug: skill.slug,
            title: skill.title || skill.slug,
            ownerName: skillOwnerName(skill),
            mine: skill.owner_id === user?.id,
            shared: skill.read_visibility === "public",
            hasScripts: skill.has_scripts === true,
            kept: Boolean(skill.kept),
            updatedAt: skill.updated_at,
          })),
      openSkill: (skillId) => navigate(skillPath(skillId)),
      vocabulary: "device",
      // The skill routes' refusals carry the reason in `detail`.
      describe: formatSkillApiError,
      maxSkillsPerRoom: async () => (await skillsClient.limits()).max_skills_per_room ?? ROOM_SKILL_LIMIT,
    },
  };
}

function useRoomSettings(roomId: string, enabled: boolean) {
  return useQuery({
    queryKey: roomSettingsKey(roomId),
    queryFn: () => webRoomSettingsClient.getRoom(roomId),
    enabled,
  });
}

/** Whole-tab states shared by both tabs: loading, or unreadable with a retry. */
function RoomReadState({ query }: { query: ReturnType<typeof useRoomSettings> }) {
  if (query.isPending)
    return (
      <PanelNotice
        icon={<Loader2 className="size-5 animate-spin" />}
        title="Loading this room’s settings…"
      />
    );
  const failure = webFailures.describe(query.error, "Could not read this room’s settings.");
  return (
    <PanelNotice
      title={failure.headline}
      detail={failure.detail ?? undefined}
      action={
        <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
          <RefreshCw className="size-3" />
          Retry
        </Button>
      }
    />
  );
}

/**
 * A group chat's Configuration tab, as Switch Console shows one: its name,
 * description and instructions, roles and room info to someone who may manage
 * it, and leaving it to anyone.
 */
function ChatConfigurationTab({ serverId, chat }: { serverId: string; chat: ChatSummary }) {
  const chatHost = useChatHost();
  const host = useWebRoomSettingsHost(chat.roomId, () => {});
  const query = useRoomSettings(chat.roomId, chat.canManage);
  const room = query.data ?? null;
  return (
    <ChatConfiguration
      room={room}
      readError={
        query.isError
          ? describe(query.error, "Could not read this chat’s description and instructions.")
          : null
      }
      canManage={chat.canManage}
      canSync={room?.permissions.canManage ?? false}
      roomAgents={chat.agents.map((agent) => {
        const name = agent.displayName ?? agent.name;
        return {
          id: agent.id,
          name,
          mark: (
            <AgentAvatar
              agentId={agent.id}
              name={name}
              iconUrl={agent.iconUrl}
              serverId={serverId}
              size={22}
            />
          ),
        };
      })}
      host={host}
      onLeave={() =>
        confirmLeaveChat(
          serverId,
          chat,
          { currentViewId: "room", roomRoomId: chat.roomId },
          chatHost,
        )
      }
    />
  );
}

/**
 * The room's Configuration tab, as Switch Console shows it: a group chat's
 * shorter page, or a room's full settings, offering what the server says the
 * viewer may change.
 */
export const RoomConfigurationTab = observer(function RoomConfigurationTab({
  serverId,
  roomId,
}: {
  serverId: string;
  roomId: string;
}) {
  const chat = useChatHost().chats.chat(roomId);
  if (chat && isConsoleGroupChatSummary(chat))
    return <ChatConfigurationTab serverId={serverId} chat={chat} />;
  return <FullRoomConfiguration serverId={serverId} roomId={roomId} />;
});

const FullRoomConfiguration = observer(function FullRoomConfiguration({
  serverId,
  roomId,
}: {
  serverId: string;
  roomId: string;
}) {
  const { canAdminTenant } = useAuth();
  const chatHost = useChatHost();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [deleting, setDeleting] = useState<RoomSettingsRoom | null>(null);
  const host = useWebRoomSettingsHost(roomId, setDeleting);
  const query = useRoomSettings(roomId, true);
  const agents = useQuery({ queryKey: ["chat-agents"], queryFn: listAgentEntries });

  if (!query.data) return <RoomReadState query={query} />;
  const room = query.data;
  const byId = new Map((agents.data ?? []).map((agent) => [agent.id, agent]));

  return (
    <>
      <RoomConfiguration
        room={room}
        permissions={room.permissions}
        administersWorkspace={canAdminTenant}
        agentNames={new Map((agents.data ?? []).map((agent) => [agent.id, agent.name]))}
        roomAgents={room.agentIds.map((id) => {
          const agent = byId.get(id);
          const name = agent ? (agent.display_name ?? agent.name) : "Agent";
          return {
            id,
            name,
            mark: (
              <AgentAvatar
                agentId={id}
                name={name}
                iconUrl={agent?.icon_url ?? null}
                serverId={serverId}
                size={22}
              />
            ),
          };
        })}
        captureTemplate={null}
        host={host}
      />
      {deleting && (
        <DeleteRoomDialog
          room={deleting}
          platformLabel={chatHost.bridgePlatformLabel}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            void chatHost.chats.refreshSummaries();
            void queryClient.invalidateQueries({ queryKey: ["chat-rooms"] });
            navigate(ROOMS_LIST_PATH);
          }}
        />
      )}
    </>
  );
});

/**
 * The room's Resources tab, as Switch Console shows it. A group chat's members
 * may read it but only its managers change it.
 */
export const RoomResourcesTab = observer(function RoomResourcesTab({ roomId }: { roomId: string }) {
  const { user, canAdminTenant } = useAuth();
  const chat = useChatHost().chats.chat(roomId);
  const groupChat = chat && isConsoleGroupChatSummary(chat) ? chat : null;
  const host = useWebRoomSettingsHost(roomId, () => {});
  // A group chat is a room too: its detail says whether it takes skills.
  const query = useRoomSettings(roomId, true);
  const permissions = groupChat
    ? { canWrite: groupChat.canManage, canAttach: groupChat.canManage, canUnlink: groupChat.canManage }
    : query.data?.permissions;
  if (!permissions) return <RoomReadState query={query} />;
  const room = query.data;
  return (
    <RoomResources
      roomId={roomId}
      permissions={permissions}
      viewer={{ id: user?.id ?? null, isAdmin: canAdminTenant }}
      host={host}
      skills={
        room?.permissions.canAttachSkills !== undefined
          ? {
              canAttach: room.permissions.canAttachSkills,
              roomName: room.name,
              readOnly: room.archived || room.frozen === true,
            }
          : undefined
      }
      skillsError={
        query.isError
          ? {
              message: host.describe(query.error, "Could not read this room's skills."),
              retry: () => void query.refetch(),
            }
          : undefined
      }
    />
  );
});

/**
 * Confirm deleting a room, as Switch Console asks it: the channel is kept
 * unless the person ticks the box to retire it as far as its platform allows,
 * and a channel that could not be retired is reported before closing.
 */
function DeleteRoomDialog({
  room,
  platformLabel,
  onClose,
  onDeleted,
}: {
  room: RoomSettingsRoom;
  platformLabel: (bridgeType: string) => string;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const [retireChannel, setRetireChannel] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [cleanup, setCleanup] = useState<string | null>(null);
  const platform = room.bridgeType ? platformLabel(room.bridgeType) : null;
  const planned = room.channelOnDelete;
  const retirable = platform !== null && isRetirable(planned) ? planned : null;
  const retire = retirable !== null && retireChannel;
  const channelText =
    platform === null
      ? null
      : retirable
        ? retire
          ? channelOnDeleteText(platform, retirable)
          : channelKeptText(platform, retirable)
        : channelOnDeleteText(platform, planned);

  async function remove() {
    setBusy(true);
    setError(null);
    try {
      const channel = await webRoomSettingsClient.deleteRoom(room.id, retire);
      const notice = platform ? channelCleanupText(platform, planned, channel) : null;
      if (notice) setCleanup(notice);
      else onDeleted();
    } catch (cause) {
      setError(describe(cause, "Could not delete the room."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => !open && !busy && !cleanup && onClose()}>
      <DialogContent>
        <DialogHeader showCloseButton={false}>
          <div className="flex items-center gap-2">
            <TriangleAlert className={cleanup ? "size-4 text-amber-500" : "size-4 text-red-500"} />
            <DialogTitle>
              {cleanup ? `“${room.name}” was deleted` : `Delete “${room.name}”?`}
            </DialogTitle>
          </div>
        </DialogHeader>
        <DialogContentArea className="space-y-3 pt-0">
          {cleanup ? (
            <p className="text-sm text-foreground-muted">{cleanup}</p>
          ) : (
            <>
              <p className="text-sm text-foreground-muted">
                This deletes the room for everyone in it, along with its conversation. It can’t be
                undone.
              </p>
              {platform && retirable ? (
                <label className="flex cursor-pointer items-start gap-2.5">
                  <Checkbox
                    checked={retireChannel}
                    disabled={busy}
                    onCheckedChange={(checked) => setRetireChannel(checked === true)}
                    className="mt-0.5"
                  />
                  <span className="flex flex-col gap-0.5">
                    <span className="text-sm font-medium">
                      {retireChannelLabel(platform, retirable)}
                    </span>
                    <span className="text-xs text-foreground-muted">{channelText}</span>
                  </span>
                </label>
              ) : (
                channelText && <p className="text-sm text-foreground-muted">{channelText}</p>
              )}
              {room.agentIds.length > 0 && (
                <p className="text-sm text-foreground-muted">
                  {room.agentIds.length}{" "}
                  {room.agentIds.length === 1 ? "agent leaves" : "agents leave"} the room. The
                  agents themselves are kept.
                </p>
              )}
              {error && <p className="text-xs text-destructive">{error}</p>}
            </>
          )}
        </DialogContentArea>
        <DialogFooter>
          {cleanup ? (
            <Button onClick={onDeleted}>Close</Button>
          ) : (
            <>
              <Button variant="outline" onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              <Button variant="destructive" onClick={() => void remove()} disabled={busy}>
                {busy ? "Deleting…" : "Delete room"}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
