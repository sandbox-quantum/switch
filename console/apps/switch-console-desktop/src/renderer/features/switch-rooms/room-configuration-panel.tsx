import {
  confirmLeaveChat,
  type ChatRemovalContext,
} from '@switch-console/chat-ui/components/chat-actions';
import {
  ChatConfiguration as ChatConfigurationView,
  PanelNotice,
  RoomConfiguration,
} from '@switch-console/chat-ui/components/room-configuration-panel';
import { AgentAvatar, useChatHost } from '@switch-console/chat-ui/host';
import { isConsoleGroupChatSummary } from '@switch-console/chat-ui/model/agent-conversations';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { type ChatSummary } from '@switch-console/switch-client/contracts/chats';
import { Loader2, RefreshCw } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { opensAsConsoleChat } from '@renderer/features/chats/console-chat-redirect';
import { chatsStore } from '@renderer/features/chats/stores/chats';
import { switchRoomsStore } from '@renderer/features/switch-servers/switch-rooms-store';
import { administersWorkspaceById } from '@renderer/features/switch-servers/workspace-admin';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { describeFailure, failureText } from '@renderer/lib/errors/describe-failure';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { appState } from '@renderer/lib/stores/app-state';
import { useWorkspaceAgents } from '@renderer/lib/stores/use-workspace-agents';
import { AgentMark, agentNameFor, useRoomDetail } from './room-participants';
import { useRoomSettingsHost } from './room-settings-host';

/**
 * A group chat's settings, read from the chat rather than the room list, which
 * an invited person is not on.
 */
const ChatConfiguration = observer(function ChatConfiguration({
  serverId,
  chat,
}: {
  serverId: string;
  chat: ChatSummary;
}) {
  const chatHost = useChatHost();
  const workspaceId = switchRoomsStore.roomWorkspaceId(chat.roomId) ?? workspacesStore.activeId;
  const detail = useRoomDetail(workspaceId, chat.roomId, chat.canManage);
  const host = useRoomSettingsHost(workspaceId ?? '', chat.roomId);
  const nav = appState.navigation;
  const context: ChatRemovalContext = {
    currentViewId: nav.currentViewId,
    chatRoomId: nav.viewParamsStore.chat?.roomId,
    roomRoomId: nav.viewParamsStore.room?.roomId,
    agentRoomId: nav.viewParamsStore.managedAgent?.roomId,
  };
  const room = workspaceId !== null ? (detail.data ?? null) : null;
  return (
    <ChatConfigurationView
      room={room}
      readError={
        detail.isError
          ? failureText(detail.error, 'Could not read this chat’s description and instructions.')
          : null
      }
      canManage={chat.canManage}
      canSync={
        room !== null && workspaceId !== null && switchRoomsStore.canDeleteRoom(workspaceId, room)
      }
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
      onLeave={() => confirmLeaveChat(serverId, chat, context, chatHost)}
    />
  );
});

/**
 * A room's settings, read one room at a time rather than from the room list,
 * which carries neither the instructions nor the membership.
 */
export const RoomConfigurationPanel = observer(function RoomConfigurationPanel({
  roomId,
}: {
  roomId: string;
}) {
  const workspaceId = switchRoomsStore.roomWorkspaceId(roomId);
  const query = useRoomDetail(workspaceId, roomId, !opensAsConsoleChat(roomId));
  const chat = chatsStore.chat(roomId);

  if (chat && chatsStore.serverId && isConsoleGroupChatSummary(chat)) {
    return <ChatConfiguration serverId={chatsStore.serverId} chat={chat} />;
  }
  if (opensAsConsoleChat(roomId)) {
    return <PanelNotice title="You no longer have access to this chat." />;
  }

  if (workspaceId === null) {
    return <PanelNotice title="This room’s workspace is still loading." />;
  }

  if (query.isPending) {
    return (
      <PanelNotice
        icon={<Loader2 className="size-5 animate-spin" />}
        title="Loading this room’s settings…"
      />
    );
  }

  if (query.isError) {
    const settingsReadFailure = describeFailure(
      query.error,
      'Could not read this room’s settings.'
    );
    return (
      <PanelNotice
        title={settingsReadFailure.headline}
        detail={settingsReadFailure.detail ?? undefined}
        action={
          <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
            <RefreshCw className="size-3" />
            Retry
          </Button>
        }
      />
    );
  }

  return <LoadedRoomConfiguration workspaceId={workspaceId} roomId={roomId} room={query.data} />;
});

const LoadedRoomConfiguration = observer(function LoadedRoomConfiguration({
  workspaceId,
  roomId,
  room,
}: {
  workspaceId: string;
  roomId: string;
  room: NonNullable<ReturnType<typeof useRoomDetail>['data']>;
}) {
  const host = useRoomSettingsHost(workspaceId, roomId);
  const { navigate } = useNavigate();
  const agents = useWorkspaceAgents(workspaceId);
  const remoteById = new Map((agents.data ?? []).map((agent) => [agent.id, agent]));
  const serverId = switchRoomsStore.roomServerId(roomId);
  return (
    <RoomConfiguration
      room={room}
      permissions={switchRoomsStore.roomPermissions(workspaceId, room)}
      administersWorkspace={administersWorkspaceById(workspaceId)}
      agentNames={new Map((agents.data ?? []).map((agent) => [agent.id, agent.name]))}
      roomAgents={room.agentIds.map((id) => ({
        id,
        name: agentNameFor(id, workspaceId, remoteById),
        mark: <AgentMark agentId={id} workspaceId={workspaceId} remoteById={remoteById} />,
      }))}
      captureTemplate={
        serverId !== null ? () => navigate('templateCapture', { serverId, roomId: room.id }) : null
      }
      host={host}
    />
  );
});
