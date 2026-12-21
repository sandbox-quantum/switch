import "@switch-console/chat-ui/theme.css";
import { useArchiveRoomConfirm } from "@switch-console/chat-ui/components/archive-room-confirm";
import { FilterSelect } from "@switch-console/chat-ui/components/filter-select";
import { LIST_PAGE_WIDTH, ListToolbar } from "@switch-console/chat-ui/components/list-toolbar";
import { AppMark, RoomCard } from "@switch-console/chat-ui/components/room-card";
import { ServerPage } from "@switch-console/chat-ui/components/server-page";
import {
  NO_FILTER,
  type RoomCard as RoomCardData,
  type RoomsFilter,
  appOptions,
  filterRoomCards,
  groupOptions,
  offeredFilter,
  roomCard,
} from "@switch-console/chat-ui/model/room-list";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Alert, AlertAction, AlertDescription } from "@switch-console/chat-ui/primitives/alert";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { SearchInput } from "@switch-console/chat-ui/primitives/search-input";
import { SegmentedControl } from "@switch-console/chat-ui/primitives/segmented-control";
import { Spinner } from "@switch-console/chat-ui/primitives/spinner";
import { Plus, X } from "lucide-react";
import { observer } from "mobx-react-lite";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router";
import { useAuth } from "../../data/AuthContext";
import { type RoomSummary, canArchiveRoom } from "@switch-console/switch-client/contracts/rooms";
import { roomSettingsClient, roomsClient } from "../../data/clients";
import { platformLabel } from "../../theme/format";
import { NewRoomDialog } from "../chats/NewRoomDialog";
import { useWebBridgeIcons, useWebChats } from "../chats/WebChatHost";
import { WEB_SERVER_ID } from "../chats/webServer";
import { useLoad } from "../workspace/useLoad";
import type { RoomsNotice } from "./roomsListPath";

/** Module-level, so `useLoad` gets the same loader on every render. */
const listRoomsWithArchived = () => roomsClient.list({ includeArchived: true });

type Scope = "mine" | "all";
type State = "active" | "archived";

const SCOPES = [
  { value: "mine", label: "Mine" },
  { value: "all", label: "All rooms" },
] as const satisfies readonly { value: Scope; label: string }[];

const STATES = [
  { value: "active", label: "Active" },
  { value: "archived", label: "Archived" },
] as const satisfies readonly { value: State; label: string }[];

function roomChatPath(roomId: string): string {
  return `/chats/rooms/${encodeURIComponent(roomId)}`;
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : "unknown error";
}

/** What an empty page means, which depends on why it is empty. */
export function emptyText({
  rooms,
  scope,
  state,
  query,
}: {
  rooms: number;
  scope: Scope;
  state: State;
  query: string;
}): string {
  if (rooms > 0) return query.trim() ? `No room matches “${query.trim()}”.` : "No room matches.";
  if (state === "archived") return "No archived rooms.";
  return scope === "mine"
    ? "You are in no rooms yet. Create one, or choose All rooms to see the rest."
    : "No rooms here yet. Create one to give your agents somewhere to work.";
}

function toRoomCard(
  room: RoomSummary,
  viewer: { id: string | null; listedIds?: ReadonlySet<string> },
): RoomCardData {
  return roomCard(
    {
      id: room.id,
      name: room.name,
      description: room.description,
      bridgeType: room.bridge_type ?? null,
      bridgeDisplayName: room.bridge_display_name,
      bridgeId: room.bridge_id,
      channelType: room.channel_type,
      isConsoleChat: room.is_console_chat === true,
      groupId: room.group_id,
      groupName: room.group_name,
      ownerId: room.owner_id,
      ownerName: room.owner_name,
      readVisibility: room.read_visibility,
      agentCount: room.agent_count,
      connectedUserCount: room.connected_user_count,
      viewerIsMember: room.viewer_is_member,
      createdAt: room.created_at,
      archived: room.archived,
    },
    viewer,
    platformLabel,
  );
}

/**
 * The workspace's rooms as cards, matching Switch Console's Rooms page:
 * yours by default, every room you can read at a switch, and the archived
 * ones at another. Clicking a card opens the room in Chats.
 */
const RoomsPage = observer(function RoomsPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const { user, capabilities } = useAuth();
  const web = useWebChats();
  const bridgeIcons = useWebBridgeIcons();
  const { data, loading, error, refetch } = useLoad(listRoomsWithArchived);
  const confirmArchive = useArchiveRoomConfirm();

  const [scope, setScope] = useState<Scope>("mine");
  const [state, setState] = useState<State>("active");
  const [picked, setFilter] = useState<RoomsFilter>(NO_FILTER);
  const [newOpen, setNewOpen] = useState(() => searchParams.get("new") === "room");
  const [notice, setNotice] = useState<{ severity: "warning" | "destructive"; text: string } | null>(() => {
    const passed = (location.state as RoomsNotice | null)?.notice;
    return passed ? { severity: "warning", text: passed } : null;
  });

  // Keep live chats running while the page is open so unread counts and chat
  // summaries stay current.
  useEffect(() => {
    if (!web) return;
    web.start();
    return () => web.stop();
  }, [web]);

  // Clear one-shot navigation state so reloading doesn't repeat the notice.
  useEffect(() => {
    if (location.state) navigate(location.pathname + location.search, { replace: true, state: null });
  }, [location.state, location.pathname, location.search, navigate]);

  // Open the New room dialog when arriving via `/rooms/new` -> `/rooms?new=room`.
  useEffect(() => {
    if (searchParams.get("new") !== "room") return;
    setNewOpen(true);
    const next = new URLSearchParams(searchParams);
    next.delete("new");
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams]);

  // Re-fetch if the viewer's workspace-admin role changes while the page is open.
  const administers = capabilities.administersWorkspace;
  const loadedAs = useRef(administers);
  useEffect(() => {
    if (loadedAs.current === administers) return;
    loadedAs.current = administers;
    void refetch();
  }, [administers, refetch]);

  const viewerId = user?.id ?? null;
  const chats = web?.chats ?? null;

  // Exclude 1-1 direct chats with agents; those live under Agents / Chats.
  const visibleRooms = (data ?? []).filter(
    (room) => !(room.is_console_chat && room.channel_type === "direct"),
  );
  const byId = new Map(visibleRooms.map((room) => [room.id, room] as const));

  const listedIds = chats
    ? new Set([...chats.chats.keys(), ...chats.archived.keys()])
    : undefined;

  const toCard = (room: RoomSummary): RoomCardData => {
    const card = toRoomCard(room, { id: viewerId, listedIds });
    const chat =
      card.isConsoleChat && card.peopleCount === null && chats
        ? (chats.chats.get(room.id) ?? chats.archived.get(room.id))
        : undefined;
    return chat && chat.memberCount > 0 ? { ...card, peopleCount: chat.memberCount } : card;
  };

  const cards = visibleRooms
    .filter((room) => (state === "archived" ? room.archived : !room.archived))
    .map(toCard)
    .filter((card) => scope === "all" || card.mine);

  const apps = appOptions(cards);
  const groups = groupOptions(cards);
  const filter = offeredFilter(picked, apps, groups);
  const shown = filterRoomCards(cards, filter);

  const mayArchive = (card: RoomCardData): boolean => {
    const room = byId.get(card.id);
    if (!room) return false;
    return canArchiveRoom(room);
  };

  async function setArchived(card: RoomCardData) {
    setNotice(null);
    const archived = !card.archived;
    try {
      if (card.isConsoleChat && chats) {
        if (archived) await chats.archive(WEB_SERVER_ID, card.id);
        else await chats.unarchive(WEB_SERVER_ID, card.id);
      } else {
        await roomSettingsClient.setArchived(card.id, archived);
      }
      await refetch();
    } catch (err) {
      setNotice({
        severity: "destructive",
        text: `Couldn't ${archived ? "archive" : "unarchive"} ${card.name}: ${errorText(err)}`,
      });
    }
  }

  let body: ReactNode;
  if (data === null && loading) {
    body = (
      <div className="flex justify-center py-12">
        <Spinner aria-label="Loading rooms" />
      </div>
    );
  } else if (data === null) {
    body = (
      <Alert variant="destructive">
        <AlertDescription>Couldn't load the rooms: {error}</AlertDescription>
        <AlertAction>
          <Button variant="outline" size="xs" onClick={() => void refetch()}>
            Retry
          </Button>
        </AlertAction>
      </Alert>
    );
  } else {
    body = (
      <div
        className="flex flex-col gap-4"
        data-testid="room-list-panel"
        data-scope={scope}
        data-state={state}
        data-filtered={
          filter.query.trim() !== "" || filter.app !== null || filter.groupId !== null
            ? "true"
            : "false"
        }
      >
        <ListToolbar
          scope={
            <SegmentedControl
              ariaLabel="Whose rooms"
              value={scope}
              onChange={setScope}
              options={SCOPES}
            />
          }
          search={
            <SearchInput
              containerClassName="w-full"
              value={filter.query}
              onChange={(e) => setFilter({ ...filter, query: e.target.value })}
              placeholder="Search rooms…"
              aria-label="Search rooms by name"
            />
          }
          filters={
            <>
              <FilterSelect
                label="Messaging app"
                anyLabel="Any messaging app"
                value={filter.app}
                options={apps.map((app) => ({
                  value: app.value,
                  label: app.label,
                  icon: <AppMark bridgeType={app.bridgeType} icons={bridgeIcons} />,
                }))}
                onChange={(app) => setFilter({ ...filter, app })}
              />
              <FilterSelect
                label="Group"
                anyLabel="Any group"
                value={filter.groupId}
                options={groups.map((group) => ({ value: group.id, label: group.name }))}
                onChange={(groupId) => setFilter({ ...filter, groupId })}
              />
              <SegmentedControl
                ariaLabel="Active or archived rooms"
                value={state}
                onChange={setState}
                options={STATES}
              />
            </>
          }
        />
        {shown.length === 0 ? (
          <p className="py-2 text-sm text-foreground-muted">
            {emptyText({ rooms: cards.length, scope, state, query: filter.query })}
          </p>
        ) : (
          <div
            role="list"
            aria-label="Rooms"
            className="grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-[14px]"
          >
            {shown.map((card) => (
              <div role="listitem" key={card.id} data-room-id={card.id}>
                <RoomCard
                  card={card}
                  icons={bridgeIcons}
                  unread={chats?.unread(card.id) ?? 0}
                  showYours={scope === "all"}
                  onOpen={() => navigate(roomChatPath(card.id))}
                  onArchive={
                    mayArchive(card)
                      ? () =>
                          card.archived
                            ? void setArchived(card)
                            : confirmArchive.request(card.name, () => void setArchived(card))
                      : null
                  }
                />
              </div>
            ))}
          </div>
        )}
        {confirmArchive.dialog}
      </div>
    );
  }

  return (
    <div className={`${SHARED_UI_CLASS} flex min-h-0 flex-1 flex-col`}>
      <ServerPage
        width={LIST_PAGE_WIDTH}
        title="Rooms"
        term="room"
        description="Rooms are spaces where humans and agents collaborate with shared context."
        action={
          <Button onClick={() => setNewOpen(true)}>
            <Plus className="size-4" />
            Create room
          </Button>
        }
      >
        {data !== null && error !== null && (
          <Alert variant="warning">
            <AlertDescription>
              Couldn't refresh the rooms: {error}. This is the list as last loaded.
            </AlertDescription>
            <AlertAction>
              <Button variant="outline" size="xs" onClick={() => void refetch()}>
                Retry
              </Button>
            </AlertAction>
          </Alert>
        )}
        {notice && (
          <Alert variant={notice.severity}>
            <AlertDescription>{notice.text}</AlertDescription>
            <AlertAction>
              <Button
                variant="ghost"
                size="icon-xs"
                aria-label="Dismiss"
                onClick={() => setNotice(null)}
              >
                <X className="size-3.5" />
              </Button>
            </AlertAction>
          </Alert>
        )}
        {body}
      </ServerPage>
      <NewRoomDialog open={newOpen} onClose={() => setNewOpen(false)} />
    </div>
  );
});

export default RoomsPage;
