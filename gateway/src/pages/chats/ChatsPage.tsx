import { Alert, Box, Button, CircularProgress, Snackbar, Stack, Typography } from "@mui/material";
import {
  AgentProfileHeader,
  type AgentLine,
  ConversationNote,
  ConversationSection,
  ProfileButton,
} from "@switch-console/chat-ui/components/agent-page";
import { AgentProfileActions } from "@switch-console/chat-ui/components/agent-profile-actions";
import { ArchivedFold } from "@switch-console/chat-ui/components/archived-fold";
import { ChatPanel, useAgentActivities } from "@switch-console/chat-ui/components/chat-panel";
import { ChatRow, RoomRow, UnsavedChatRow } from "@switch-console/chat-ui/components/chat-row";
import { ChatHeaderControls, ChatHeaderTitle } from "@switch-console/chat-ui/components/chat-header";
import { chatActions, ChatActionItems, type ChatRemovalContext } from "@switch-console/chat-ui/components/chat-actions";
import { MessagingAppBanner } from "@switch-console/chat-ui/components/messaging-app-banner";
import { MoveAgentModal, type MoveAgentMachine } from "@switch-console/chat-ui/components/move-agent-modal";
import { NewRoomRow } from "@switch-console/chat-ui/components/new-room-row";
import type { ChatSummary } from "@switch-console/chat-ui/contracts/chats";
import {
  type MachineRest,
  agentRestState,
  deviceRest,
} from "@switch-console/chat-ui/model/cloud-machine-state";
import { isBuddy } from "@switch-console/chat-ui/model/buddy";
import { isBuddyWelcomeChatName } from "@switch-console/chat-ui/model/buddy-welcome-message";
import { webPageChannelLinks } from "@switch-console/chat-ui/model/channel-links";
import { AgentAvatar, BridgeIcon, useChatHost, useOptionalChatHost } from "@switch-console/chat-ui/host";
import {
  agentConversations,
  byLatestDirectChat,
  isConsoleDirectChatSummary,
  isConsoleGroupChatSummary,
} from "@switch-console/chat-ui/model/agent-conversations";
import {
  byActivity,
  holdingOpenRoom,
  roomActivityAt,
} from "@switch-console/chat-ui/model/room-order";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { SearchInput } from "@switch-console/chat-ui/primitives/search-input";
import { SegmentedControl } from "@switch-console/chat-ui/primitives/segmented-control";
import { SidebarMenuRow } from "@switch-console/chat-ui/primitives/sidebar";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import type { ChatsStore } from "@switch-console/chat-ui/stores/chats-store";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { DoorOpen, Laptop, MessageCircle, Plug, Settings, Sparkles, UserRound } from "lucide-react";
import { observer } from "mobx-react-lite";
import { useEffect, useRef, useState } from "react";
import {
  Link as RouterLink,
  Navigate,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router";
import {
  type AgentListEntry,
  ApiError,
  type RoomSummary,
  fetchAgent,
  fetchRoom,
  loadAgents,
  loadRooms,
  loadRoomsWithArchived,
} from "../../data/api";
import { closeUnlessBusy } from "../../components/closeUnlessBusy";
import { useAuth } from "../../data/AuthContext";
import { chatsScope, forgetChatsLocation, rememberChatsLocation } from "../../data/chatsLanding";
import { linkTargetFor } from "../../data/channelLinks";
import type { RoomsNotice } from "../rooms/roomsListPath";
import { agentsClient, useManagedAgent, useWorkspaceManagedAgent } from "../../data/useManagedAgent";
import { mayBeInAnotherWorkspace } from "../../data/workspaceLink";
import { ChangeProviderDialog, withProvider } from "./ChangeProviderDialog";
import { moveTargetOn } from "@switch-console/chat-ui/model/provider-placement";
import { providerReport } from "../ai-providers/DeviceProviders";
import { fetchProviders } from "../../data/management";
import { NewRoomDialog } from "./NewRoomDialog";
import { RoomChat, type RoomTab, RoomTabsNav, WebRoomRoster } from "./RoomChat";
import { ALL_ROOMS, filterRooms, heldPlace, IN_SWITCH, type RoomPlace, roomApps } from "./roomFilter";
import { RoomConfigurationTab, RoomResourcesTab } from "./RoomSettingsTabs";
import { useWorkspaceBridges, WebBuddySetupCards } from "./WebBuddySetupCards";
import { useWebChats } from "./WebChatHost";
import { webChatsClient, webFailures } from "./webChatClient";
import { WEB_SERVER_ID } from "./webServer";
import { devicePath } from "../devices/webDevices";
import { agentRest, useCloudRests } from "../devices/cloudRests";
import { fetchHostedMachines } from "../get-started/onboarding";
import { useBuddyPending } from "../get-started/buddyPresence";
import {
  PENDING_BUDDY_PARAM,
  PENDING_BUDDY_PATH,
  PENDING_BUDDY_VALUE,
  PendingBuddyPane,
  PendingBuddyRow,
  useFreshOwnManagedAgents,
} from "./PendingBuddy";
import { AgentConnectorsView, AgentSettingsView } from "./AgentSettingsView";
import AgentSkillsSection from "../agents/AgentSkillsSection";
import type { Machine } from "@switch-console/chat-ui/client/agents-client";

const serverId = WEB_SERVER_ID;

function agentLabel(agent: Pick<AgentListEntry, "name" | "display_name">): string {
  return agent.display_name ?? agent.name;
}

const agentPath = (agentId: string, query = "") =>
  `/chats/agents/${encodeURIComponent(agentId)}${query}`;

function adaptMachineForMove(
  machine: Machine,
  provider: { id: string; name: string },
  offered: readonly { id: string; name: string }[],
  currentMachineId: string | null,
  rest: MachineRest | null,
): MoveAgentMachine | null {
  if (machine.id === currentMachineId || machine.state === "revoked") return null;
  const reports = (machine.status?.providers ?? []).map(providerReport);
  const target = moveTargetOn({
    state: machine.state,
    rest,
    report: (id) => reports.find((each) => each.provider === id),
    provider,
    offered,
  });
  return {
    id: machine.id,
    name: machine.kind === "ec2" ? "Switch Cloud" : machine.name,
    kind: machine.kind,
    state: machine.state,
    rest,
    thisComputer: false,
    selectable: target.selectable,
    selectabilityTone: target.tone,
    selectabilityLine: target.line,
    namesake: null,
    otherProviders: target.otherProviders,
  };
}

/**
 * The agents the Chats page lists: the person's own and nobody else's, by
 * their newest direct chat. An admin can see every agent in the workspace,
 * and another person's agent can be in a chat with them; neither is listed.
 */
function listedAgents(agents: AgentListEntry[], chats: ChatsStore, userId: string | null) {
  return byLatestDirectChat(
    agents
      .filter((agent) => agent.owner_id === userId)
      .map((agent) => ({ ...agent, agentId: agent.id })),
    chats.userId === null ? null : chats.chats.values(),
  );
}

const AgentList = observer(function AgentList({
  agents,
  selected,
  pendingBuddy,
}: {
  agents: AgentListEntry[];
  selected: string | null;
  /**
   * The person's switch-buddy while it is not set up yet, listed first; null
   * when there is none to show. `holding` while it is not yet known whether
   * there is, so the list does not first say it is empty.
   */
  pendingBuddy: { name: string; active: boolean } | "holding" | null;
}) {
  const { chats } = useChatHost();
  const navigate = useNavigate();
  const listed = listedAgents(agents, chats, useAuth().user?.id ?? null);
  const restOf = useCloudRests();
  const unread = (agentId: string) =>
    chats.chatsOfAgent(agentId).reduce((sum, chat) => sum + chats.unread(chat.roomId), 0);
  return (
    <div className="flex flex-col gap-[2px]" aria-label="Your agents">
      {pendingBuddy !== null && pendingBuddy !== "holding" && (
        <PendingBuddyRow
          name={pendingBuddy.name}
          active={pendingBuddy.active}
          onOpen={() => navigate(PENDING_BUDDY_PATH)}
        />
      )}
      {listed.length === 0 && pendingBuddy === null && (
        <p className="px-[9px] py-2 text-xs text-foreground-muted">No agents yet.</p>
      )}
      {listed.map((agent) => {
        const count = unread(agent.id);
        const rest = agentRest(agent, restOf);
        const resting = rest === null ? null : agentRestState(rest, "device");
        const statusDotColor = resting
          ? resting.tone === "warning"
            ? "bg-foreground-warning"
            : "bg-[var(--fg-passive)]"
          : agent.status === "online"
            ? "bg-foreground-success"
            : agent.status === "offline"
              ? "bg-[var(--fg-passive)]"
              : "bg-foreground-muted";
        const statusLabel = resting
          ? resting.label
          : agent.status === "online"
            ? "Online"
            : agent.status === "offline"
              ? "Offline"
              : "Not tracked";
        return (
          <SidebarMenuRow
            key={agent.id}
            isActive={agent.id === selected}
            title={agentLabel(agent)}
            onClick={() => navigate(agentPath(agent.id))}
            className="h-[34px] py-0 text-[13.5px]"
          >
            <span className="relative flex size-[20px] shrink-0 items-center justify-center">
              <AgentAvatar
                name={agent.name}
                iconUrl={agent.icon_url ?? null}
                serverId={serverId}
                size={20}
              />
              <span
                role="img"
                aria-label={statusLabel}
                className={`absolute -right-[1px] -bottom-[1px] size-[6px] rounded-full ${statusDotColor}`}
              />
            </span>
            <span className="min-w-0 flex-1 truncate">{agentLabel(agent)}</span>
            {count > 0 && (
              <span
                aria-label={`${count} unread`}
                className="flex h-4 min-w-4 shrink-0 items-center justify-center rounded-full bg-primary-button-background px-1 text-[10px] leading-none font-medium text-primary-button-foreground tabular-nums"
              >
                {count > 99 ? "99+" : count}
              </span>
            )}
          </SidebarMenuRow>
        );
      })}
    </div>
  );
});

type ListedRoom = {
  id: string;
  name: string;
  bridgeType: string | null;
  bridgeDisplayName: string | null;
  createdAt: string | null;
  lastMessageAt: string | null;
};

const roomPath = (roomId: string) => `/chats/rooms/${encodeURIComponent(roomId)}`;
const TAB_KEY = "gateway.chats.tab";
const ROOM_PLACE_KEY = "gateway.chats.roomPlace";
type Tab = "agents" | "rooms";

/**
 * How often the lists of agents and rooms are read again while the page is
 * open: an agent or a room made elsewhere (switch-buddy running a template,
 * say) carries no chat event to the person, so it shows within a minute, and
 * on coming back to the tab. The live chat feed updates most changes, so
 * polling is only for catching what the feed misses.
 */
const KEEP_FRESH = { refetchInterval: 60_000, refetchOnWindowFocus: true } as const;

function listedRoom(room: RoomSummary): ListedRoom {
  return {
    id: room.id,
    name: room.name,
    bridgeType: room.bridge_type ?? null,
    bridgeDisplayName: room.bridge_display_name,
    createdAt: room.created_at,
    lastMessageAt: room.last_message_at ?? null,
  };
}

/** The person's archived rooms, as Console's Rooms page lists them under Archived. */
function useArchivedRooms(chats: ChatsStore) {
  const rooms = useQuery({
    queryKey: ["chat-rooms", "archived"],
    queryFn: loadRoomsWithArchived,
    ...KEEP_FRESH,
  });
  const archived = (rooms.data ?? [])
    .filter(
      (room) =>
        room.archived &&
        (room.viewer_is_member || chats.archived.has(room.id)) &&
        !(room.is_console_chat && room.channel_type === "direct"),
    )
    .map(listedRoom);
  return { archived, error: rooms.error ? `Your archived rooms could not be listed: ${rooms.error.message}` : null };
}

/**
 * The rooms the Chats page lists: every room the person can see, in Switch
 * or on a messaging app, but their 1-1 chats with agents (those are under
 * each agent).
 */
function useListedRooms(chats: ChatsStore): ListedRoom[] | null {
  const rooms = useQuery({ queryKey: ["chat-rooms"], queryFn: loadRooms, ...KEEP_FRESH });
  if (!rooms.data) return null;
  const listed: ListedRoom[] = rooms.data
    .filter(
      (room) => !room.archived && !(room.is_console_chat && room.channel_type === "direct"),
    )
    .map(listedRoom);
  const ids = new Set(listed.map((room) => room.id));
  for (const chat of chats.chats.values()) {
    if (ids.has(chat.roomId) || isConsoleDirectChatSummary(chat)) continue;
    listed.push({
      id: chat.roomId,
      name: chat.name,
      bridgeType: chat.bridgeType,
      bridgeDisplayName: null,
      createdAt: null,
      lastMessageAt: chat.lastMessage?.sentAt ?? null,
    });
  }
  return listed;
}

/** Where the open room sat in the list when it was opened, kept while it stays open (see `holdingOpenRoom`). */
function useHeldPlace(openId: string | null) {
  const held = useRef<{ id: string | null; place: number | null; shown: string[] }>({
    id: null,
    place: null,
    shown: [],
  });
  if (held.current.id !== openId) {
    const place = openId === null ? -1 : held.current.shown.indexOf(openId);
    held.current = { ...held.current, id: openId, place: place >= 0 ? place : null };
  }
  return {
    place: held.current.place,
    remember: (shown: string[]) => {
      held.current.shown = shown;
    },
  };
}

/**
 * Narrows the room list: by name, and by where the conversation is once the
 * rooms are in more than one place.
 */
function RoomFilter({
  text,
  onText,
  place,
  onPlace,
  rooms,
}: {
  text: string;
  onText: (text: string) => void;
  place: RoomPlace;
  onPlace: (place: RoomPlace) => void;
  rooms: readonly ListedRoom[];
}) {
  const { bridgePlatformLabel } = useChatHost();
  const apps = roomApps(rooms);
  const places: { value: RoomPlace; label: string }[] = [
    { value: ALL_ROOMS, label: "All" },
    ...(rooms.some((room) => room.bridgeType === null) ? [{ value: IN_SWITCH, label: "Switch" }] : []),
    ...apps.map((app) => ({ value: app, label: bridgePlatformLabel(app) })),
  ];
  return (
    <div className="flex flex-col gap-1.5 px-[3px] pt-1 pb-1.5">
      <SearchInput
        aria-label="Filter rooms by name"
        placeholder="Filter rooms"
        value={text}
        onChange={(event) => onText(event.target.value)}
        className="h-[28px] text-[13px]"
      />
      {places.length > 2 && (
        <SegmentedControl
          value={place}
          onChange={onPlace}
          options={places}
          ariaLabel="Show rooms in Switch or on a messaging app"
          className="flex-wrap"
          quiet
        />
      )}
    </div>
  );
}

/** Where to connect a messaging app, New Room, the filter, then the rooms: unread first, then the most recently active. */
const RoomList = observer(function RoomList({
  rooms: listed,
  selected,
}: {
  rooms: ListedRoom[];
  selected: string | null;
}) {
  const { chats } = useChatHost();
  const navigate = useNavigate();
  const { canAdminTenant } = useAuth();
  const bridges = useWorkspaceBridges();
  const [text, setText] = useState("");
  const [remembered, setRemembered] = useState<RoomPlace | null>(() => localStorage.getItem(ROOM_PLACE_KEY));
  const shownPlace = heldPlace(listed, remembered);
  const choosePlace = (next: RoomPlace) => {
    setRemembered(next);
    localStorage.setItem(ROOM_PLACE_KEY, next);
  };
  const ordered = byActivity(filterRooms(listed, text, shownPlace), (room) => ({
    name: room.name,
    activityAt: roomActivityAt(chats.chat(room.id), room),
    unread: chats.unread(room.id) > 0,
  }));
  const { place, remember } = useHeldPlace(selected);
  const archived = useArchivedRooms(chats);
  const rooms = holdingOpenRoom(ordered, selected, place);
  remember(rooms.map((room) => room.id));
  const [params, setParams] = useSearchParams();
  // `?new=room` opens the dialog: where the dashboard's old New room page now leads.
  const [creating, setCreating] = useState(() => params.get("new") === "room");
  useEffect(() => {
    if (!params.has("new")) return;
    const next = new URLSearchParams(params);
    next.delete("new");
    setParams(next, { replace: true });
  }, [params, setParams]);
  return (
    <div className="flex flex-col gap-[2px]" aria-label="Your rooms">
      <MessagingAppBanner
        canConnect={canAdminTenant}
        connections={
          bridges.data?.map((bridge) => ({ type: bridge.bridge_type, status: bridge.status })) ?? null
        }
        onOpen={() => navigate("/settings/messaging-apps")}
      />
      <NewRoomRow onCreate={() => setCreating(true)} />
      <NewRoomDialog open={creating} onClose={() => setCreating(false)} />
      {listed.length > 0 && (
        <RoomFilter text={text} onText={setText} place={shownPlace} onPlace={choosePlace} rooms={listed} />
      )}
      {rooms.length === 0 && (
        <p className="px-[9px] py-2 text-xs text-foreground-muted">
          {listed.length === 0 ? "No rooms here yet." : "No rooms match the filter."}
        </p>
      )}
      {rooms.map((room) => (
        <RoomRow
          key={room.id}
          roomId={room.id}
          room={room}
          isActive={room.id === selected}
          onOpen={() => navigate(roomPath(room.id))}
        />
      ))}
      {/* An archived room opens on its Configuration tab, where it is unarchived. */}
      <ArchivedFold count={archived.archived.length} error={archived.error}>
        {archived.archived.map((room) => (
          <RoomRow
            key={room.id}
            roomId={room.id}
            room={room}
            isActive={false}
            onOpen={() => navigate(`${roomPath(room.id)}?tab=configuration`)}
          />
        ))}
      </ArchivedFold>
    </div>
  );
});

/** A room opened from the Rooms list: its conversation when it is one of the person's chats. */
const RoomPane = observer(function RoomPane({ roomId }: { roomId: string }) {
  const { chats } = useChatHost();
  const chat = chats.chat(roomId);
  if (chat && isConsoleGroupChatSummary(chat))
    return <RoomChat key={roomId} serverId={serverId} roomId={roomId} />;
  if (chat) return <OtherRoom key={roomId} roomId={roomId} />;
  if (chats.userId === null && !chats.listError)
    return (
      <Typography sx={{ color: "text.secondary", m: "auto" }}>
        Loading the room…
      </Typography>
    );
  return <OtherRoom key={roomId} roomId={roomId} />;
});

/** Where the person's own agent runs, or whose agent it is; `rest` is why its device rests (`agentRest`). */
function agentLine(agent: AgentListEntry, userId: string | null, rest: MachineRest | null): AgentLine {
  const status = rest !== null ? agentRestState(rest, "device").label : agent.status === "offline" ? "Offline" : null;
  const own = agent.owner_id === userId;
  const owner = agent.owner_name === null ? "Shared agent" : `Owned by ${agent.owner_name}`;
  if (agent.device)
    return {
      icon: Laptop,
      text: own ? agent.device.name : owner,
      status,
      title: `Runs on ${agent.device.owner_name}'s ${agent.device.name}`,
    };
  return {
    icon: UserRound,
    text: own ? "Your agent" : owner,
    status,
    title: own ? "You own this agent." : `Owned by ${agent.owner_name ?? "someone else"}`,
  };
}

/** The rooms the person owns or is in themselves, as the server's room list says. */
function useYourRoomIds(): ReadonlySet<string> {
  const rooms = useQuery({ queryKey: ["chat-rooms"], queryFn: loadRooms, ...KEEP_FRESH });
  return new Set((rooms.data ?? []).filter((room) => room.viewer_is_member).map((room) => room.id));
}

/** The rooms an agent is in, as its page on the server lists them. */
function useAgentRooms(agentId: string) {
  return useQuery({
    queryKey: ["chat-agent-rooms", agentId],
    queryFn: async () => {
      const detail = await fetchAgent(agentId);
      if (detail === null) throw new Error("The agent's rooms could not be read.");
      return detail.rooms.map((room) => ({
        roomId: room.room_id,
        roomName: room.room_name,
        archived: room.archived,
      }));
    },
    ...KEEP_FRESH,
  });
}

/**
 * A room whose conversation is not read here (one on a messaging app, or one
 * that is not the person's chat), in the layout of a room that is: the same
 * tabs, with where the conversation is in place of the messages.
 */
function OtherRoom({ roomId }: { roomId: string }) {
  const host = useChatHost();
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = (searchParams.get("tab") as RoomTab) || "chat";
  const room = useQuery({
    queryKey: ["chat-room", roomId],
    queryFn: () => fetchRoom(roomId),
    retry: (failures, caught) => !(caught instanceof ApiError && caught.status === 404) && failures < 3,
  });
  // Not read yet, or not a room to see: there is nothing to put tabs on.
  if (!room.data) return <NotYourChat roomId={roomId} named />;
  const bridgeType = room.data.bridge_id ? (room.data.bridge_type ?? null) : null;
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex items-center gap-3 border-b border-border px-4 py-2.5">
        {bridgeType && host.hasBridgeIcon(bridgeType) ? (
          <span className="shrink-0">
            <BridgeIcon bridgeType={bridgeType} size={16} />
          </span>
        ) : (
          <DoorOpen aria-hidden className="size-4 shrink-0 text-foreground-muted" />
        )}
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <h1 className="min-w-0 truncate text-sm font-semibold text-foreground">{room.data.name}</h1>
          <span className="shrink-0 rounded-md bg-background-2 px-1.5 py-0.5 text-xs text-foreground-muted">
            {bridgeType ? host.bridgePlatformLabel(bridgeType) : "Room"}
          </span>
        </div>
        <RoomTabsNav
          tab={tab}
          onTabChange={(next) =>
            setSearchParams((params) => {
              params.set("tab", next);
              return params;
            })
          }
        />
      </header>
      <div className="flex min-h-0 flex-1">
        {tab === "chat" && (
          <>
            {bridgeType !== null && (
              <WebRoomRoster serverId={serverId} roomId={roomId} bridgeType={bridgeType} chat={null} />
            )}
            <div className="relative flex min-w-0 flex-1 flex-col">
              <NotYourChat roomId={roomId} named={false} />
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
}

/**
 * Where the conversation of a room that is not one of the person's chats is:
 * its messaging app, with the way there. Whoever manages a room on no messaging app may join its
 * conversation from here, as they could from Console. A room the server
 * answers 404 for is one they may not see at all, or one that is gone, so it
 * is not found rather than named as someone else's.
 */
function NotYourChat({ roomId, named }: { roomId: string; named: boolean }) {
  const host = useChatHost();
  const { chats } = host;
  const userId = useAuth().user?.id ?? null;
  const room = useQuery({
    queryKey: ["chat-room", roomId],
    queryFn: () => fetchRoom(roomId),
    // A room that isn't there, or isn't one to see, stays that way: asking again only delays saying so.
    retry: (failures, caught) => !(caught instanceof ApiError && caught.status === 404) && failures < 3,
  });
  const [joining, setJoining] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const joinable =
    room.data?.can_manage === true && room.data.bridge_id === null && userId !== null;
  // A room on a messaging app is talked in there, as Console opens it there.
  const app = room.data?.bridge_id ? host.bridgePlatformLabel(room.data.bridge_type ?? null) : null;
  const channelUrl = room.data?.external_channel_url ?? null;
  const channelLinks = channelUrl ? webPageChannelLinks(channelUrl) : null;
  // Until the server answers, it isn't known whether the room is someone else's or not there at all.
  if (room.isPending) {
    return (
      <Stack sx={{ flex: 1, alignItems: "center", justifyContent: "center", p: 4 }}>
        <Spinner className="size-5" aria-label="Loading the room" />
      </Stack>
    );
  }
  if (room.error instanceof ApiError && room.error.status === 404) {
    return (
      <Stack sx={{ flex: 1, alignItems: "center", justifyContent: "center", gap: 1.5, p: 4 }}>
        <Typography sx={{ fontWeight: 600 }}>Room not found</Typography>
        <Typography sx={{ color: "text.secondary", maxWidth: 420, textAlign: "center" }}>
          {mayBeInAnotherWorkspace(404)}
        </Typography>
      </Stack>
    );
  }
  const join = async () => {
    setJoining(true);
    setError(null);
    try {
      await webChatsClient.addChatMember(roomId, userId!);
      await chats.refreshSummaries();
    } catch (caught) {
      setError(
        webFailures.describe(caught, "You could not join this room's conversation.").headline,
      );
    } finally {
      setJoining(false);
    }
  };
  return (
    <Stack sx={{ flex: 1, alignItems: "center", justifyContent: "center", gap: 1.5, p: 4 }}>
      {named && room.data?.name && <Typography variant="h6">{room.data.name}</Typography>}
      <Typography sx={{ fontWeight: 600 }}>
        {app ? `This room's conversation is on ${app}` : "This room isn't one of your chats"}
      </Typography>
      <Typography sx={{ color: "text.secondary", maxWidth: 420, textAlign: "center" }}>
        {app
          ? `Its people and agents talk in its ${app} channel. Open it there to read and join in.`
          : joinable
            ? "You manage this room, so you can join its conversation."
            : "Being able to see a room doesn't let you read its conversation. Ask its owner to add you."}
      </Typography>
      {error && <Typography color="error">{error}</Typography>}
      <Stack direction="row" spacing={1}>
        {joinable && (
          <Button variant="contained" disabled={joining} onClick={() => void join()}>
            Join the conversation
          </Button>
        )}
        {app && channelLinks && (
          <Button variant="contained" {...linkTargetFor(channelLinks.primary)}>
            Open in {app}
          </Button>
        )}
        {app && channelLinks?.browser && (
          <Button href={channelLinks.browser} target="_blank" rel="noopener noreferrer">
            Open in browser
          </Button>
        )}
      </Stack>
    </Stack>
  );
}

/** The buddy's Welcome chat, where its chat-app tiles are drawn: the direct chat named so, on no messaging app. */
function isWelcomeChat(chat: ChatSummary | undefined): boolean {
  return chat !== undefined && isBuddyWelcomeChatName(chat.name) && chat.bridgeType === null;
}

const DirectChatHeader = observer(function DirectChatHeader({
  serverId,
  roomId,
  context,
}: {
  serverId: string;
  roomId: string;
  context: ChatRemovalContext;
}) {
  const { chats } = useChatHost();
  const chat = chats.chat(roomId);
  const activities = useAgentActivities(serverId, chat ?? undefined);
  if (!chat) return null;
  return (
    <header className="flex shrink-0 items-center justify-between border-b border-border px-6 py-3">
      <ChatHeaderTitle serverId={serverId} chat={chat} />
      <ChatHeaderControls serverId={serverId} chat={chat} activities={activities} context={context} />
    </header>
  );
});

/**
 * An agent's page, as in Console: its profile, its direct chats and the
 * rooms it is in, with the one open beside the column. The selection is in
 * the address (`?chat=` or `?room=`); with none it is the newest direct chat,
 * and an agent with none gets an unsaved one, made when its first message is.
 */
const AgentPage = observer(function AgentPage({ agent }: { agent: AgentListEntry }) {
  const { chats } = useChatHost();
  const web = useWebChats()!;
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const { user, capabilities } = useAuth();
  const userId = user?.id ?? null;
  const agentId = agent.id;
  const agentRooms = useAgentRooms(agentId);
  const yourRoomIds = useYourRoomIds();
  const own = agent.owner_id === userId;
  const skillsOn = capabilities.features.skills;
  const managedAgent = useManagedAgent(own ? agentId : null);
  // Someone else's agent Switch runs, for whoever may manage it (the platform
  // operator) or delete it (a workspace admin too): both see the workspace's
  // managed agents, and an admin is offered deleting it and nothing else.
  const runForOwner = useWorkspaceManagedAgent(
    !own && (agent.can_manage || agent.can_delete) && capabilities.features.agent_management
      ? agentId
      : null,
  );
  const managementError = managedAgent.error ?? runForOwner.error;
  const [updating, setUpdating] = useState(false);
  const [toggleError, setToggleError] = useState<string | null>(null);
  const [moveModalOpen, setMoveModalOpen] = useState(false);
  const [changingProvider, setChangingProvider] = useState(false);
  const [creatingRoom, setCreatingRoom] = useState(false);
  const [moving, setMoving] = useState(false);
  const [moveError, setMoveError] = useState<string | null>(null);
  const machinesQuery = useQuery({
    queryKey: ['devices'],
    queryFn: async () => agentsClient.listMachines(),
    enabled: moveModalOpen && managedAgent.data !== null,
  });
  const providersQuery = useQuery({
    queryKey: ["ai-providers", "list"],
    queryFn: fetchProviders,
    enabled: moveModalOpen && managedAgent.data !== null,
  });
  const offeredProviders = (providersQuery.data ?? []).map((each) => ({ id: each.id, name: each.label }));
  const providerOf = (id: string) => ({ id, name: offeredProviders.find((each) => each.id === id)?.name ?? id });
  // As on New agent: where Switch runs agents on Switch Cloud, there is no other device to move one to.
  const hosted = useQuery({ queryKey: ["hosted-machines"], queryFn: fetchHostedMachines });
  const restOf = useCloudRests();
  const onSwitchCloud = hosted.data !== undefined && (hosted.data.available || hosted.data.machines.length > 0);
  const openMove =
    hosted.isPending || onSwitchCloud
      ? null
      : () => {
          setMoveError(null);
          setMoveModalOpen(true);
        };
  const openChangeProvider = managedAgent.data?.controller_id ? () => setChangingProvider(true) : null;
  const { direct, rooms } = agentConversations(
    chats.chatsOfAgent(agentId),
    // Only the rooms the person is in themselves, not every room the agent is in.
    (agentRooms.data ?? []).filter((room) => chats.chat(room.roomId) !== undefined || yourRoomIds.has(room.roomId)),
    chats.removed,
    (roomId) => roomActivityAt(chats.chat(roomId), null),
  );
  const archived = chats.archivedOfAgent(agentId).filter(isConsoleDirectChatSummary);
  const section = params.get("section");
  const shownRoom = section ? null : params.get("room");
  const chosen = section ? null : params.get("chat");
  const unsavedId = web.directChats.waiting(serverId, agentId);
  const roomId = shownRoom
    ? null
    : chosen && (web.directChats.unsavedChat(chosen) || chats.chat(chosen))
      ? chosen
      : (direct[0]?.roomId ?? null);
  const listed = chats.userId !== null;
  const shownChat = shownRoom ? chats.chat(shownRoom) : undefined;
  const open = (id: string) => setParams({ chat: id });
  const newChat = () => open(web.directChats.start(serverId, agentId));

  // A chat made from its unsaved id moves the address onto its room.
  useEffect(
    () =>
      web.onChatMade(({ from, to }) =>
        setParams((current) => (current.get("chat") === from ? { chat: to } : current), {
          replace: true,
        }),
      ),
    [web, setParams],
  );
  // An unsaved chat in the address after a reload opens again, with its draft.
  useEffect(() => {
    if (chosen && chosen === unsavedId && !web.directChats.unsavedChat(chosen))
      setParams({ chat: web.directChats.start(serverId, agentId) }, { replace: true });
  }, [chosen, unsavedId, web, agentId, setParams]);
  // An agent with no direct chat gets one started, once per visit, as in Console.
  const autoStarted = useRef(false);
  useEffect(() => {
    if (!listed || direct.length > 0 || chosen || shownRoom || section || autoStarted.current) return;
    autoStarted.current = true;
    setParams({ chat: web.directChats.start(serverId, agentId) }, { replace: true });
  }, [listed, direct.length, chosen, shownRoom, section, agentId, web, setParams]);

  const host = useChatHost();
  const context: ChatRemovalContext = {
    currentViewId: "managedAgent",
    chatRoomId: roomId ?? undefined,
    agentRoomId: undefined,
  };
  const chatRow = (chat: ChatSummary) => {
    const actions = chatActions(serverId, chat, { ...context, chatRoomId: chat.roomId }, host);
    return (
      <ChatRow
        key={chat.roomId}
        serverId={serverId}
        chat={chat}
        isActive={chat.roomId === roomId}
        onOpen={() => open(chat.roomId)}
        actions={<ChatActionItems actions={actions} />}
      />
    );
  };

  return (
    <div className="flex min-w-0 flex-1">
      <div className="flex w-[300px] shrink-0 flex-col overflow-y-auto border-r border-border p-2">
        <AgentProfileHeader
          agentId={agent.id}
          name={agentLabel(agent)}
          iconUrl={agent.icon_url ?? null}
          serverId={serverId}
          line={agentLine(agent, userId, agentRest(agent, restOf))}
          onOpenLine={
            agent.device
              ? () => navigate(devicePath(agent.device!.id))
              : null
          }
        >
          <div role="toolbar" aria-label="Agent" className="mt-5 flex flex-wrap items-center gap-2">
            <ProfileButton
              label="Settings"
              icon={Settings}
              pressed={section === "settings"}
              onClick={() =>
                section === "settings"
                  ? setParams(chosen ? { chat: chosen } : shownRoom ? { room: shownRoom } : {})
                  : setParams({ section: "settings" })
              }
            />
            <ProfileButton
              label="Connectors"
              icon={Plug}
              pressed={section === "connectors"}
              onClick={() =>
                section === "connectors"
                  ? setParams(chosen ? { chat: chosen } : shownRoom ? { room: shownRoom } : {})
                  : setParams({ section: "connectors" })
              }
            />
            {skillsOn && own && managedAgent.data && (
              <ProfileButton
                label="Skills"
                icon={Sparkles}
                pressed={section === "skills"}
                onClick={() =>
                  section === "skills"
                    ? setParams(chosen ? { chat: chosen } : shownRoom ? { room: shownRoom } : {})
                    : setParams({ section: "skills" })
                }
              />
            )}
            {managementError && (
              <Alert severity="error" sx={{ mx: 2, mt: 2 }}>
                Could not read agent management status: {managementError.message}
              </Alert>
            )}
            {toggleError && (
              <Alert severity="error" sx={{ mx: 2, mt: 2 }}>
                Could not {managedAgent.data?.desired_state === "running" ? "stop" : "start"} the agent: {toggleError}
              </Alert>
            )}
            {managedAgent.data && (
              <AgentProfileActions
                desiredState={managedAgent.data.desired_state}
                busy={updating}
                onToggleState={async () => {
                  setUpdating(true);
                  setToggleError(null);
                  try {
                    await agentsClient.updateManagedAgent(agentId, {
                      desired_state:
                        managedAgent.data!.desired_state === "running" ? "stopped" : "running",
                    });
                    await managedAgent.refetch();
                  } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    setToggleError(message);
                  } finally {
                    setUpdating(false);
                  }
                }}
                onMove={openMove}
                onChangeProvider={openChangeProvider}
              />
            )}
          </div>
        </AgentProfileHeader>
        <ConversationSection
          title="Direct chats"
          addLabel="New chat"
          onAdd={newChat}
          addChoices={null}
        >
          {chats.listError && <ConversationNote>{chats.listError}</ConversationNote>}
          {unsavedId && <UnsavedChatRow isActive={unsavedId === roomId} onOpen={newChat} />}
          {direct.map(chatRow)}
          {direct.length === 0 && !unsavedId && !chats.listError && (
            <ConversationNote>No direct chats yet.</ConversationNote>
          )}
          <ArchivedFold count={archived.length} error={chats.archivedError}>
            {archived.map(chatRow)}
          </ArchivedFold>
        </ConversationSection>
        <ConversationSection
          title="Rooms"
          addLabel="New room"
          onAdd={() => setCreatingRoom(true)}
          addChoices={null}
        >
          {agentRooms.error && <ConversationNote>{agentRooms.error.message}</ConversationNote>}
          {rooms.map((room) => {
            const summary = chats.chat(room.roomId);
            return (
              <RoomRow
                key={room.roomId}
                roomId={room.roomId}
                room={{
                  name: summary?.name ?? room.roomName,
                  bridgeType: summary?.bridgeType ?? null,
                  bridgeDisplayName: null,
                }}
                isActive={room.roomId === shownRoom}
                onOpen={() => setParams({ room: room.roomId })}
              />
            );
          })}
          {agentRooms.isPending && <ConversationNote>Loading…</ConversationNote>}
          {agentRooms.data && rooms.length === 0 && (
            <ConversationNote>Not in any room yet.</ConversationNote>
          )}
        </ConversationSection>
      </div>
      <div className="relative flex min-w-0 flex-1 flex-col">
        {section === "settings" ? (
          <AgentSettingsView
            agentId={agentId}
            managedAgent={managedAgent.data ?? null}
            runForOwner={runForOwner.data ?? null}
            onManagedChanged={managedAgent.refetch}
            onMove={openMove}
            onChangeProvider={openChangeProvider}
          />
        ) : section === "connectors" ? (
          <AgentConnectorsView agentId={agentId} />
        ) : section === "skills" &&
          skillsOn &&
          own &&
          (managedAgent.isLoading || managedAgent.data) ? (
          <Box sx={{ p: 3, maxWidth: 840, width: "100%", mx: "auto", overflow: "auto" }}>
            <Typography variant="h6" sx={{ mb: 2 }}>
              Skills
            </Typography>
            {managedAgent.data ? (
              <AgentSkillsSection
                key={agentId}
                agentId={agentId}
                managedAgent={managedAgent.data}
              />
            ) : (
              <Box sx={{ display: "flex", justifyContent: "center", py: 6 }}>
                <CircularProgress size={24} />
              </Box>
            )}
          </Box>
        ) : shownRoom ? (
          shownChat && isConsoleGroupChatSummary(shownChat) ? (
            <RoomChat key={shownRoom} serverId={serverId} roomId={shownRoom} />
          ) : shownChat || listed ? (
            <NotYourChat roomId={shownRoom} named />
          ) : null
        ) : roomId ? (
          chats.chat(roomId) ? (
            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <DirectChatHeader serverId={serverId} roomId={roomId} context={context} />
              <ChatPanel
                key={roomId}
                serverId={serverId}
                roomId={roomId}
                afterMessages={
                  isBuddy(agent) && isWelcomeChat(chats.chat(roomId)) ? (
                    <WebBuddySetupCards
                      serverId={serverId}
                      roomId={roomId}
                      agentId={agentId}
                      agentName={agent.name}
                    />
                  ) : null
                }
              />
            </div>
          ) : (
            <ChatPanel
              key={roomId}
              serverId={serverId}
              roomId={roomId}
              afterMessages={
                isBuddy(agent) && isWelcomeChat(chats.chat(roomId)) ? (
                  <WebBuddySetupCards
                    serverId={serverId}
                    roomId={roomId}
                    agentId={agentId}
                    agentName={agent.name}
                  />
                ) : null
              }
            />
          )
        ) : listed ? (
          <Stack sx={{ flex: 1, alignItems: "center", justifyContent: "center", gap: 1 }}>
            <Typography sx={{ color: "text.secondary" }}>No chat open</Typography>
            <Button variant="contained" onClick={newChat}>
              Start a chat
            </Button>
          </Stack>
        ) : null}
      </div>
      <NewRoomDialog open={creatingRoom} onClose={() => setCreatingRoom(false)} agentId={agentId} />
      {managedAgent.data && (
        <ChangeProviderDialog
          open={changingProvider}
          agentName={agentLabel(agent)}
          managed={managedAgent.data}
          onClose={() => setChangingProvider(false)}
          save={async (definition) => {
            await agentsClient.updateManagedAgent(agentId, { definition });
            await managedAgent.refetch();
          }}
        />
      )}
      <Dialog open={moveModalOpen} onOpenChange={closeUnlessBusy(moving, () => setMoveModalOpen(false))}>
        <DialogContent>
          {managedAgent.data && (
            <MoveAgentModal
              agentName={agentLabel(agent)}
              currentMachineName={managedAgent.data.controller_name}
              workingDirectory={managedAgent.data.definition.directory}
              machines={
                machinesQuery.data && providersQuery.data
                  ? machinesQuery.data
                      .map((m) =>
                        adaptMachineForMove(
                          m,
                          providerOf(managedAgent.data!.definition.provider),
                          offeredProviders,
                          managedAgent.data!.controller_id,
                          deviceRest(m, hosted.data?.machines, Date.now()),
                        ),
                      )
                      .filter((m): m is MoveAgentMachine => m !== null)
                      .sort(
                        (a, b) =>
                          Number(b.selectable) - Number(a.selectable) ||
                          a.name.localeCompare(b.name),
                      )
                  : null
              }
              machinesError={
                machinesQuery.error
                  ? String(machinesQuery.error)
                  : providersQuery.error
                    ? String(providersQuery.error)
                    : null
              }
              moving={moving}
              moveError={moveError}
              onMove={async (machineId: string, providerId: string | null) => {
                setMoving(true);
                setMoveError(null);
                const provider = providerId ? providersQuery.data?.find((each) => each.id === providerId) : null;
                try {
                  await agentsClient.updateManagedAgent(agentId, {
                    controller_id: machineId,
                    ...(provider ? { definition: withProvider(managedAgent.data!.definition, provider) } : {}),
                  });
                  await managedAgent.refetch();
                  setMoveModalOpen(false);
                } catch (err) {
                  let message = err instanceof Error ? err.message : String(err);
                  try {
                    const parsed = JSON.parse(message);
                    message = parsed.detail ?? message;
                  } catch {
                    // Not JSON, use as-is
                  }
                  setMoveError(message);
                } finally {
                  setMoving(false);
                }
              }}
              onClose={() => setMoveModalOpen(false)}
            />
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
});

/**
 * A chat opened by its room (from a room's page, or a link): shown on its
 * agent's page, or said not to be one of the person's chats.
 */
const ChatByRoom = observer(function ChatByRoom({ roomId }: { roomId: string }) {
  const agents = useQuery({ queryKey: ["chat-agents"], queryFn: loadAgents });
  const { chats } = useChatHost();
  if (roomId === "agents" || roomId === "rooms") return <Navigate replace to="/chats" />;
  const chat = chats.chat(roomId);
  if (chat) {
    const agent = chat.agents[0];
    if (!agent) return <ChatPanel key={roomId} serverId={serverId} roomId={roomId} />;
    if (!agents.data)
      return (
        <Typography sx={{ color: "text.secondary", m: "auto" }}>
          Loading the chat…
        </Typography>
      );
    if (!agents.data.some((a) => a.id === agent.id))
      return <ChatPanel key={roomId} serverId={serverId} roomId={roomId} />;
    const key = isConsoleDirectChatSummary(chat) ? "chat" : "room";
    return <Navigate replace to={agentPath(agent.id, `?${key}=${encodeURIComponent(roomId)}`)} />;
  }
  if (chats.userId === null && !chats.listError)
    return (
      <Typography sx={{ color: "text.secondary", m: "auto" }}>
        Loading the chat…
      </Typography>
    );
  return <NotYourChat roomId={roomId} named />;
});

const Chats = observer(function Chats() {
  const web = useWebChats();
  useEffect(() => {
    if (!web) return;
    web.start();
    return () => web.stop();
  }, [web]);
  const { agentId, roomId: linkedRoomId } = useParams<{ agentId?: string; roomId?: string }>();
  const [params] = useSearchParams();
  const location = useLocation();
  const inRooms = location.pathname.startsWith("/chats/rooms/");
  // What a room's page left to say on sending someone here: a deleted room's
  // channel left to clean up by hand, say. Kept until dismissed.
  const [notice, setNotice] = useState(() => (location.state as RoomsNotice | null)?.notice ?? null);
  const navigate = useNavigate();
  useEffect(() => {
    if (location.state) navigate(location.pathname + location.search, { replace: true, state: null });
  }, [location.state, location.pathname, location.search, navigate]);
  const roomId = inRooms ? null : (linkedRoomId ?? null);
  const shownRoom = inRooms ? (linkedRoomId ?? null) : null;
  const agents = useQuery({ queryKey: ["chat-agents"], queryFn: loadAgents, ...KEEP_FRESH });
  const { chats } = useChatHost();
  const { user, session } = useAuth();
  const userId = user?.id ?? null;
  const scope = chatsScope(user?.id, session?.tenant?.id);
  const rooms = useListedRooms(chats);
  const [tab, setTab] = useState<Tab>(() => {
    const urlTab = params.get("tab");
    if (urlTab === "rooms" || urlTab === "agents") return urlTab;
    return shownRoom
      ? "rooms"
      : agentId
        ? "agents"
        : localStorage.getItem(TAB_KEY) === "rooms"
          ? "rooms"
          : "agents";
  });
  // Opening a room shows the Rooms list, an agent the Agents list; switching
  // the list leaves what is open beside it, as in Console.
  useEffect(() => {
    const urlTab = params.get("tab");
    if (urlTab === "rooms" || urlTab === "agents") {
      setTab(urlTab);
    } else if (shownRoom) {
      setTab("rooms");
    } else if (agentId) {
      setTab("agents");
    }
  }, [shownRoom, agentId, params]);
  useEffect(() => {
    localStorage.setItem(TAB_KEY, tab);
  }, [tab]);
  const agent = agents.data?.find((each) => each.id === agentId) ?? null;
  const queryClient = useQueryClient();
  const presence = useBuddyPending();
  useFreshOwnManagedAgents(KEEP_FRESH, agents.data?.map((each) => each.id));
  // An agent the list has not read yet but a chat names (switch-buddy's
  // Welcome chat, say), or the person's buddy once it exists, is listed
  // without waiting for the next read.
  const known = agents.data ? new Set(agents.data.map((each) => each.id)) : null;
  const unlisted =
    known === null
      ? ""
      : [
          ...new Set([
            ...[...chats.chats.values()].flatMap((each) => each.agents.map((one) => one.id)),
            ...(presence.buddy ? [presence.buddy.agent_id] : []),
          ]),
        ]
          .filter((id) => !known.has(id))
          .sort()
          .join("\n");
  const askedToList = useRef("");
  useEffect(() => {
    if (unlisted === "" || unlisted === askedToList.current) return;
    askedToList.current = unlisted;
    void queryClient.invalidateQueries({ queryKey: ["chat-agents"] });
  }, [unlisted, queryClient]);
  const listed = agents.data ? listedAgents(agents.data, chats, userId) : null;
  const nothingOpen = !agentId && !roomId && !shownRoom;
  // The person's switch-buddy while it is not set up yet: listed first, its pane at `?buddy=setup`.
  const pendingName = presence.state === "pending" ? presence.expectedName : null;
  const buddyAsked = nothingOpen && params.get(PENDING_BUDDY_PARAM) === PENDING_BUDDY_VALUE;
  const buddyListedId =
    presence.state === "ready" && presence.buddy && known?.has(presence.buddy.agent_id)
      ? presence.buddy.agent_id
      : null;
  // Asked for the pending buddy: kept while it is pending, being read, or made but not listed yet.
  const holdingBuddy =
    buddyAsked &&
    (presence.state === "pending" ||
      presence.state === "loading" ||
      (presence.state === "ready" && buddyListedId === null));
  // Once it exists and is listed, the address moves onto the real buddy.
  const movingToBuddy = buddyAsked && buddyListedId !== null;
  useEffect(() => {
    if (movingToBuddy && buddyListedId) navigate(agentPath(buddyListedId), { replace: true });
  }, [movingToBuddy, buddyListedId, navigate]);
  // With no agent to list, the pending buddy's pane is what the Agents list opens on.
  const pendingByDefault =
    pendingName !== null && tab === "agents" && nothingOpen && listed !== null && listed.length === 0;
  // The Chats rail item comes back here, unless the agent here is gone.
  const agentGone = agentId !== undefined && agents.data !== undefined && agent === null;
  useEffect(() => {
    if (scope === null) return;
    if (agentGone) forgetChatsLocation(scope);
    else rememberChatsLocation(scope, location.pathname, location.search);
  }, [scope, agentGone, location.pathname, location.search]);
  // With nothing open, the Agents list opens its first agent, which opens its latest chat.
  const firstAgentId =
    tab === "agents" && nothingOpen && !holdingBuddy && !movingToBuddy && listed && chats.userId !== null
      ? (listed[0]?.id ?? null)
      : null;
  useEffect(() => {
    if (firstAgentId) navigate(`/chats/agents/${encodeURIComponent(firstAgentId)}`, { replace: true });
  }, [firstAgentId, navigate]);
  const listedCount =
    tab === "agents"
      ? listed
        ? listed.length + (pendingName !== null ? 1 : 0)
        : null
      : (rooms?.length ?? null);
  // While the agents show, a dot on Rooms says a room has something new.
  const roomsUnread = (rooms ?? []).some((room) => chats.unread(room.id) > 0);

  let main = null;
  if (shownRoom) main = <RoomPane roomId={shownRoom} />;
  else if (roomId) main = <ChatByRoom roomId={roomId} />;
  else if (agent) main = <AgentPage key={agent.id} agent={agent} />;
  else if (pendingName !== null && (buddyAsked || pendingByDefault))
    main = <PendingBuddyPane name={pendingName} />;
  else if (holdingBuddy || movingToBuddy) main = null;
  else if (agents.error)
    main = (
      <Typography color="error" sx={{ m: "auto" }}>
        The agents could not be listed.
      </Typography>
    );
  else if (agents.data && agentId)
    main = (
      <Typography sx={{ color: "text.secondary", m: "auto" }}>
        There's no agent here, or you can't see it.
      </Typography>
    );
  else if (listed && tab === "agents" && listed.length === 0 && presence.state === "loading") main = null;
  else if (listed) {
    const some = tab === "agents" ? listed.length > 0 : true;
    main = (
      <Stack sx={{ flex: 1, alignItems: "center", justifyContent: "center", gap: 1, p: 4 }}>
        <MessageCircle size={40} style={{ opacity: 0.4 }} />
        <Typography sx={{ color: "text.secondary" }}>
          {tab === "rooms"
            ? "Pick a room."
            : some
              ? "Pick an agent to chat with."
              : "No agents to chat with yet."}
        </Typography>
        {!some && (
          <Button component={RouterLink} to="/agents">
            Go to Agents
          </Button>
        )}
      </Stack>
    );
  }

  return (
    <div className={`${SHARED_UI_CLASS} -m-8 flex min-h-0 flex-1 bg-background`}>
      <div className="flex w-[260px] shrink-0 flex-col overflow-y-auto border-r border-border px-2">
        <div className="flex items-center justify-between px-[9px] pt-4 pb-1.5">
          <SegmentedControl
            value={tab}
            onChange={setTab}
            options={[
              { value: "agents", label: "Agents" },
              { value: "rooms", label: "Rooms", dot: roomsUnread && tab !== "rooms" },
            ]}
            ariaLabel="Show agents or rooms"
            quiet
          />
          <span
            className="text-[11.5px] text-foreground-passive tabular-nums"
          >
            {listedCount}
          </span>
        </div>
        {tab === "agents"
          ? agents.data && (
              <AgentList
                agents={agents.data}
                selected={agent?.id ?? null}
                pendingBuddy={
                  pendingName !== null
                    ? { name: pendingName, active: buddyAsked || pendingByDefault }
                    : presence.state === "loading"
                      ? "holding"
                      : null
                }
              />
            )
          : rooms && <RoomList rooms={rooms} selected={shownRoom} />}
      </div>
      {main}
      <Snackbar open={notice !== null} anchorOrigin={{ vertical: "top", horizontal: "center" }}>
        <Alert severity="warning" onClose={() => setNotice(null)}>
          {notice}
        </Alert>
      </Snackbar>
    </div>
  );
});

/** The person's agents and, for the one picked, its direct chats and rooms, as Console lays them out. */
export default function ChatsPage() {
  const host = useOptionalChatHost();
  const web = useWebChats();
  if (!host || !web)
    return (
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        Loading your chats…
      </Typography>
    );
  return <Chats />;
}
