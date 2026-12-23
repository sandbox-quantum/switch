import { AddParticipantsPanel } from "@switch-console/chat-ui/components/add-participants-panel";
import { ChatPanel, useAgentActivities } from "@switch-console/chat-ui/components/chat-panel";
import { ChatHeaderTitle, ChatHeaderControls } from "@switch-console/chat-ui/components/chat-header";
import {
  type RosterAgent,
  type RosterPerson,
  RoomRoster,
} from "@switch-console/chat-ui/components/room-roster";
import { type ChatSummary } from "@switch-console/switch-client/contracts/chats";
import { chatAgentNaming } from "@switch-console/chat-ui/model/agent-naming";
import {
  agentParticipant,
  type Participant,
  personParticipant,
} from "@switch-console/chat-ui/model/participant-search";
import { canAddToChat, isConsoleGroupChatSummary } from "@switch-console/chat-ui/model/agent-conversations";
import { AgentAvatar, useChatHost } from "@switch-console/chat-ui/host";
import { Button } from "@switch-console/chat-ui/primitives/button";
import {
  Dialog,
  DialogContent,
  DialogContentArea,
  DialogHeader,
  DialogTitle,
} from "@switch-console/chat-ui/primitives/dialog";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { DoorOpen } from "lucide-react";
import { observer } from "mobx-react-lite";
import { type ComponentProps, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { useAuth } from "../../data/AuthContext";
import type { AgentListEntry } from "@switch-console/switch-client/contracts/agents";
import { agentDirectory } from "../../data/clients";
import { roomsClient } from "../../data/clients";
import { RoomConfigurationTab, RoomResourcesTab } from "./RoomSettingsTabs";
import { useInvitePeople } from "../../layout/useInvitePeople";
import { webChatsClient, webFailures } from "./webChatClient";
import { WEB_PARTICIPANT_MARKS } from "./WebChatHost";

const listAgentEntries = () => agentDirectory.listEntries();

export type RoomTab = "chat" | "resources" | "configuration";

export const RoomChat = observer(function RoomChat({
  serverId,
  roomId,
}: {
  serverId: string;
  roomId: string;
}) {
  const { chats } = useChatHost();
  const chat = chats.chat(roomId);
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = (searchParams.get("tab") as RoomTab) || "chat";
  const activities = useAgentActivities(serverId, chat ?? undefined);
  const context = {
    currentViewId: "room",
    chatRoomId: undefined,
    roomRoomId: roomId,
    agentRoomId: undefined,
  };
  if (!chat) return null;
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <RoomHeader
        serverId={serverId}
        chat={chat}
        tab={tab}
        onTabChange={(next) => setSearchParams(p => { p.set('tab', next); return p; })}
        activities={activities}
        context={context}
      />
      <div className="flex min-h-0 flex-1">
        {tab === "chat" && (
          <>
            <WebRoomRoster serverId={serverId} roomId={roomId} bridgeType={chat.bridgeType} chat={chat} />
            <div className="relative flex min-w-0 flex-1 flex-col">
              <ChatPanel key={roomId} serverId={serverId} roomId={roomId} />
            </div>
          </>
        )}
        {tab === "resources" && (
          <div className="min-h-0 min-w-0 flex-1">
            <RoomResourcesTab roomId={roomId} />
          </div>
        )}
        {tab === "configuration" && (
          <div className="min-h-0 min-w-0 flex-1">
            <RoomConfigurationTab serverId={serverId} roomId={roomId} />
          </div>
        )}
      </div>
    </div>
  );
});

function RoomHeader({
  serverId,
  chat,
  tab,
  onTabChange,
  activities,
  context,
}: {
  serverId: string;
  chat: ChatSummary;
  tab: RoomTab;
  onTabChange: (tab: RoomTab) => void;
  activities: ReturnType<typeof useAgentActivities>;
  context: { currentViewId: string; chatRoomId?: string; roomRoomId?: string; agentRoomId?: string };
}) {
  const host = useChatHost();
  const inSwitch = chat.bridgeType === null;
  return (
    <header className="flex items-center gap-3 border-b border-border px-4 py-2.5">
      <DoorOpen aria-hidden className="size-4 shrink-0 text-foreground-muted" />
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex min-w-0 items-center gap-2">
          <ChatHeaderTitle serverId={serverId} chat={chat} />
          <span className="shrink-0 rounded-md bg-background-2 px-1.5 py-0.5 text-xs text-foreground-muted">
            {inSwitch
              ? isConsoleGroupChatSummary(chat)
                ? "Group chat"
                : "Chat"
              : host.bridgePlatformLabel(chat.bridgeType)}
          </span>
        </div>
      </div>
      <RoomTabsNav tab={tab} onTabChange={onTabChange} />
      <ChatHeaderControls
        serverId={serverId}
        chat={chat}
        activities={activities}
        context={context}
      />
    </header>
  );
}

/** The room's tabs, the same for a room talked in here and one talked in on a messaging app. */
export function RoomTabsNav({ tab, onTabChange }: { tab: RoomTab; onTabChange: (tab: RoomTab) => void }) {
  const tabs: { value: RoomTab; label: string }[] = [
    { value: "chat", label: "Chat" },
    { value: "resources", label: "Resources" },
    { value: "configuration", label: "Configuration" },
  ];
  return (
    <nav aria-label="Room" className="flex shrink-0 items-center gap-1">
      {tabs.map(({ value, label }) => (
        <Button
          key={value}
          size="sm"
          variant={tab === value ? "secondary" : "ghost"}
          aria-current={tab === value ? "page" : undefined}
          onClick={() => onTabChange(value)}
        >
          {label}
        </Button>
      ))}
    </nav>
  );
}

/**
 * Who is in the room, from the web's own reads: the chat's members, or the
 * room's roster on Switch. `chat` is the person's chat there, or null for a
 * room that is not one of their chats (one talked in on a messaging app).
 */
export const WebRoomRoster = observer(function WebRoomRoster({
  serverId,
  roomId,
  bridgeType,
  chat,
}: {
  serverId: string;
  roomId: string;
  bridgeType: string | null;
  chat: ChatSummary | null;
}) {
  const { chats, isOwnBuddy } = useChatHost();
  const { user, session } = useAuth();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [adding, setAdding] = useState(false);
  const inSwitch = bridgeType === null;
  const viewerId = user?.id ?? null;

  const room = useQuery({
    queryKey: ["chat-room-roster", roomId],
    queryFn: () => roomsClient.get(roomId),
    refetchInterval: 15_000,
  });
  const members = useQuery({
    // Keyed by who the pushed summary says is in the room, so a person an
    // agent adds or removes shows without this page's own refresh.
    queryKey: ["chat-members", roomId, chat?.memberUserIds.join(",") ?? ""],
    queryFn: () => webChatsClient.listChatMembers(roomId),
    enabled: inSwitch,
  });
  const agents = useQuery({ queryKey: ["chat-agents"], queryFn: listAgentEntries });
  const byId = new Map((agents.data ?? []).map((agent) => [agent.id, agent]));
  const chatAgents = new Map((chat?.agents ?? []).map((agent) => [agent.id, agent]));
  const detail = room.data ?? null;
  const agentIds = inSwitch ? [...chatAgents.keys()] : (detail?.agent_ids ?? []);
  const groupChat = chat !== null && isConsoleGroupChatSummary(chat) ? chat : null;
  const manageChat = groupChat !== null && groupChat.canManage;
  const addToChat = groupChat !== null && canAddToChat(groupChat);
  const manageRoom = !inSwitch && detail?.can_manage === true;

  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["chat-room-roster", roomId] }),
      queryClient.invalidateQueries({ queryKey: ["chat-members", roomId] }),
      chats.refreshSummaries(),
    ]);
  };

  const agentRows: RosterAgent[] = agentIds.map((agentId) => {
    const listed = byId.get(agentId);
    const inChat = chatAgents.get(agentId);
    const named = inChat ?? (listed ? { name: listed.name, displayName: listed.display_name ?? null } : null);
    const { label, uniqueName } = named
      ? chatAgentNaming(named, isOwnBuddy(serverId, agentId))
      : { label: "Agent", uniqueName: null };
    const ownedHere = listed?.owner_id !== null && listed?.owner_id === viewerId;
    return {
      id: agentId,
      label,
      uniqueName,
      mark: (
        <span className="flex size-7 shrink-0 items-center justify-center">
          <AgentAvatar
            agentId={agentId}
            name={label}
            iconUrl={inChat?.iconUrl ?? listed?.icon_url ?? null}
            serverId={serverId}
            size={26}
          />
        </span>
      ),
      status: detail?.agent_statuses[agentId],
      roles: (detail?.roles ?? [])
        .filter((role) => listed && role.held_by.includes(listed.name))
        .map((role) => role.name),
      open: ownedHere
        ? () =>
            navigate(
              `/chats/agents/${encodeURIComponent(agentId)}?room=${encodeURIComponent(roomId)}`,
            )
        : null,
      joinEvents: null,
      remove: manageChat
        ? async () => {
            await webChatsClient.removeChatAgent(roomId, agentId);
            chats.dropAgent(roomId, agentId);
          }
        : manageRoom || (ownedHere && !inSwitch)
          ? async () => {
              await roomsClient.removeAgent(roomId, agentId);
              await refresh();
            }
          : null,
    };
  });

  const people: RosterPerson[] = inSwitch
    ? (members.data ?? []).map((member) => ({
        key: member.userId,
        name: member.name,
        userId: member.userId,
        fullName: null,
        detail: member.isOwner ? "owner" : null,
        actions:
          manageChat && !member.isOwner
            ? [
                {
                  label: "Remove from room",
                  run: async () => {
                    await webChatsClient.removeChatMember(roomId, member.userId);
                    await refresh();
                  },
                  failure: `Could not remove ${member.name}.`,
                  destructive: true,
                },
              ]
            : [],
      }))
    : (detail?.connected_user_names ?? []).map((name) => ({
        key: name,
        name,
        userId: null,
        fullName: null,
        detail: null,
        actions: [],
      }));

  const admins =
    !inSwitch && detail?.room_admins && detail.room_admins.length > 0 ? detail.room_admins : null;

  return (
    <RoomRoster
      addParticipants={addToChat ? () => setAdding(true) : null}
      agents={{
        title: "Agents",
        count: agentIds.length,
        onAdd: manageRoom ? () => setAdding(true) : null,
        addLabel: "Add agents",
        rows: room.isError && !inSwitch ? [] : agentRows,
        empty:
          room.isError && !inSwitch
            ? webFailures.describe(room.error, "Could not read who is in this room.").headline
            : agentIds.length === 0
              ? "No agents in this room yet."
              : null,
        notes: [],
      }}
      people={{
        title: inSwitch ? "People" : "People seen here",
        count: people.length,
        onAdd: null,
        addLabel: "Add people",
        rows: people,
        empty:
          people.length > 0
            ? null
            : inSwitch
              ? "Nobody else is here yet."
              : "Nobody has been seen here yet.",
        notes: inSwitch
          ? []
          : ["People who posted here or were added through Switch. The channel may have more."],
      }}
      admins={
        admins && {
          title: "Room admins",
          count: admins.length,
          onAdd: null,
          addLabel: "Add room admin",
          rows: admins.map((admin) => ({
            key: admin.user_id,
            name: admin.name ?? "Someone",
            userId: admin.user_id,
            fullName: null,
            detail: admin.user_id === viewerId ? "you" : null,
            actions: [],
          })),
          empty: null,
          notes: [],
        }
      }
      describe={(cause, fallback) => webFailures.describe(cause, fallback).headline}
      dialog={
        <Dialog open={adding} onOpenChange={(open) => !open && setAdding(false)}>
          <DialogContent className="sm:max-w-md">
            <DialogHeader>
              <DialogTitle>{inSwitch ? "Add participants" : "Add agents"}</DialogTitle>
            </DialogHeader>
            <DialogContentArea className="flex flex-col gap-3 pt-0">
              {adding && (
                <AddToRoom
                  roomId={roomId}
                  inSwitch={inSwitch}
                  serverId={serverId}
                  tenantId={session?.tenant?.id ?? null}
                  viewerId={viewerId}
                  agents={agents.data ?? null}
                  agentsError={agents.error}
                  agentIds={new Set(agentIds)}
                  memberIds={new Set((members.data ?? []).map((member) => member.userId))}
                  onAdded={refresh}
                />
              )}
            </DialogContentArea>
          </DialogContent>
        </Dialog>
      }
    />
  );
});

const ADD_PARTICIPANT_INPUT = "room-add-participant";

function SmallButton(props: ComponentProps<typeof Button>) {
  return <Button variant="outline" size="sm" {...props} />;
}

/**
 * The Add participants dialog Console has: agents and, to a chat in Switch,
 * the workspace's people, found in one field and added together. A room on a
 * messaging app takes agents only, those the server lets the viewer invite.
 */
function AddToRoom({
  roomId,
  inSwitch,
  serverId,
  tenantId,
  viewerId,
  agents,
  agentsError,
  agentIds,
  memberIds,
  onAdded,
}: {
  roomId: string;
  inSwitch: boolean;
  serverId: string;
  tenantId: string | null;
  viewerId: string | null;
  agents: AgentListEntry[] | null;
  agentsError: unknown;
  agentIds: Set<string>;
  memberIds: Set<string>;
  onAdded: () => Promise<void>;
}) {
  const { isOwnBuddy } = useChatHost();
  const { capabilities } = useAuth();
  const invite = useInvitePeople();
  const allowed = useQuery({
    queryKey: ["chat-agent-candidates", roomId],
    queryFn: () => webChatsClient.listAgentCandidates(roomId),
    enabled: inSwitch,
  });
  const invitable = useQuery({
    queryKey: ["room-agent-candidates", roomId],
    queryFn: () => roomsClient.agentCandidates(roomId),
    enabled: !inSwitch,
  });
  const people = useQuery({
    queryKey: ["workspace-members", tenantId],
    queryFn: () => webChatsClient.listWorkspaceMembers(tenantId as string),
    enabled: inSwitch && tenantId !== null,
  });
  const offered = inSwitch
    ? new Set(allowed.data ?? [])
    : invitable.data === null
      ? null
      : new Set(invitable.data ?? []);
  const candidates: Participant[] = [
    ...(agents ?? [])
      .filter((agent) => !agentIds.has(agent.id) && (offered === null || offered.has(agent.id)))
      .map((agent) =>
        agentParticipant(
          {
            id: agent.id,
            name: agent.name,
            displayName: agent.display_name ?? null,
            iconUrl: agent.icon_url ?? null,
          },
          agent.owner_id !== null && agent.owner_id === viewerId
            ? "Your agent"
            : (agent.owner_name ?? "Shared agent"),
          isOwnBuddy(serverId, agent.id),
        ),
      ),
    ...(inSwitch
      ? (people.data ?? [])
          .filter((person) => !person.serviceAccount && !memberIds.has(person.userId))
          .map(personParticipant)
      : []),
  ];
  const describe = (cause: unknown) => webFailures.describe(cause, "It could not be added.").headline;
  const errors: string[] = [];
  const agentFailure = agentsError ?? (inSwitch ? allowed.error : invitable.error);
  if (agentFailure) errors.push(webFailures.describe(agentFailure, "Could not list the agents.").headline);
  if (inSwitch && tenantId === null) errors.push("This workspace has no tenant to list people from.");
  else if (people.isError) errors.push(webFailures.describe(people.error, "Could not list the people.").headline);

  return (
    <>
      <AddParticipantsPanel
        inputId={ADD_PARTICIPANT_INPUT}
        serverId={serverId}
        candidates={candidates}
        loading={
          agents === null ||
          (inSwitch ? allowed.isPending || (tenantId !== null && people.isPending) : invitable.isPending)
        }
        errors={errors}
        add={async (participant) => {
          if (participant.kind === "person") await webChatsClient.addChatMember(roomId, participant.id);
          else if (inSwitch) await webChatsClient.addChatAgent(roomId, participant.id);
          else await roomsClient.addAgents(roomId, [participant.id], []);
          await onAdded();
        }}
        describe={describe}
        hint={
          inSwitch && (
            <p className="px-1 text-xs text-foreground-muted">
              Don&apos;t see someone?{" "}
              {invite.canInvite ? (
                <button
                  type="button"
                  className="cursor-pointer underline hover:text-foreground"
                  onClick={invite.open}
                >
                  Invite them to the {capabilities.membersFromDirectory ? "organization" : "workspace"}
                </button>
              ) : capabilities.membersFromDirectory ? (
                "Ask an admin of your organization to invite them."
              ) : (
                "Ask a workspace admin to invite them."
              )}
            </p>
          )
        }
        marks={WEB_PARTICIPANT_MARKS}
        ConfirmButton={SmallButton}
      />
      {invite.dialog}
    </>
  );
}
