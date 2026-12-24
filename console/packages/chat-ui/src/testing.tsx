import type { AgentActivities } from '@switch-console/switch-client/stores/chat-activity-store';
import type { ChatsStore } from '@switch-console/switch-client/stores/chats-store';
import { createElement, type ReactNode } from 'react';
import { type ChatHost, ChatHostProvider } from './host';

/**
 * A host for drawing chat components in tests: no stores behind it unless a
 * test passes them, no network, plain avatars and icons, light mode.
 */
export function stubChatHost(overrides: Partial<ChatHost> = {}): ChatHost {
  return {
    chats: { userId: 'me' } as ChatsStore,
    activities: { peek: () => undefined, feedDown: new Map() } as unknown as AgentActivities,
    unsavedChat: () => undefined,
    sent: () => {},
    draftOwner: () => ({ userId: 'me', workspaceId: 'w' }),
    commands: async () => [],
    media: async () => {
      throw new Error('No media in this test.');
    },
    saveAttachment: async () => {},
    openLink: () => {},
    isOwnBuddy: () => false,
    useAskBuddy: () => null,
    isModalOpen: () => false,
    toast: () => {},
    bridgePlatformLabel: (bridgeType) => bridgeType ?? 'messaging app',
    hasBridgeIcon: () => false,
    useChatPeople: () => ({ members: [], known: [] }),
    useGroupChats: () => true,
    useConnectorName: () => null,
    useDarkMode: () => false,
    useAgentAccent: () => null,
    AgentAvatar: ({ name, iconUrl, size }) =>
      createElement('span', {
        'data-agent-avatar': name,
        'data-icon-url': iconUrl ?? undefined,
        style: { width: size, height: size },
      }),
    BridgeIcon: ({ bridgeType }) => createElement('span', { 'data-bridge-icon': bridgeType }),
    confirm: async () => true,
    rename: async () => null,
    reconnectFeed: async () => {},
    navigate: () => {},
    isOpenChat: () => false,
    leaveOpenChat: () => {},
    ...overrides,
  };
}

/** `children` drawn under {@link stubChatHost}. */
export function withChatHost(children: ReactNode, overrides: Partial<ChatHost> = {}) {
  return <ChatHostProvider host={stubChatHost(overrides)}>{children}</ChatHostProvider>;
}
