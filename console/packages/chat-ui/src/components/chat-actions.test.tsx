import type { ChatSummary } from '@switch-console/switch-client/contracts/chats';
import type { ChatsStore } from '@switch-console/switch-client/stores/chats-store';
import { describe, it, expect, vi } from 'vitest';
import { stubChatHost } from '../testing';
import { chatActions, confirmLeaveChat, type ChatRemovalContext } from './chat-actions';

describe('chat-actions', () => {
  const serverId = 'test-server';
  const mockChat: ChatSummary = {
    roomId: 'test-room',
    name: 'Test Chat',
    channelType: 'direct',
    bridgeType: null,
    channelName: null,
    agents: [],
    canManage: true,
    ownsAgent: false,
    memberUserIds: [],
    memberCount: 0,
    unreadCount: 0,
    lastMessage: null,
  };

  const mockContext: ChatRemovalContext = {
    currentViewId: 'managedAgent',
    agentRoomId: 'test-room',
  };

  it('calls leaveOpenChat when archiving the currently open chat', async () => {
    const isOpenChat = vi.fn(() => true);
    const leaveOpenChat = vi.fn();
    const archive = vi.fn().mockResolvedValue(undefined);
    const host = stubChatHost({
      isOpenChat,
      leaveOpenChat,
      chats: {
        userId: 'me',
        archive,
        archived: new Map(),
      } as unknown as ChatsStore,
    });

    const actions = chatActions(serverId, mockChat, mockContext, host);
    const archiveAction = actions.find((a) => a.key === 'archive');
    expect(archiveAction).toBeDefined();

    archiveAction!.run();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(archive).toHaveBeenCalledWith(serverId, 'test-room');
    expect(isOpenChat).toHaveBeenCalledWith('test-room');
    expect(leaveOpenChat).toHaveBeenCalledWith('test-room');
  });

  it('calls leaveOpenChat when deleting the currently open chat', async () => {
    const isOpenChat = vi.fn(() => true);
    const leaveOpenChat = vi.fn();
    const deleteChat = vi.fn().mockResolvedValue(undefined);
    const confirm = vi.fn().mockResolvedValue(true);
    const host = stubChatHost({
      isOpenChat,
      leaveOpenChat,
      confirm,
      chats: {
        userId: 'me',
        delete: deleteChat,
        archived: new Map(),
      } as unknown as ChatsStore,
    });

    const actions = chatActions(serverId, mockChat, mockContext, host);
    const deleteAction = actions.find((a) => a.key === 'delete');
    expect(deleteAction).toBeDefined();

    deleteAction!.run();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(confirm).toHaveBeenCalled();
    expect(deleteChat).toHaveBeenCalledWith(serverId, 'test-room');
    expect(isOpenChat).toHaveBeenCalledWith('test-room');
    expect(leaveOpenChat).toHaveBeenCalledWith('test-room');
  });

  it('calls leaveOpenChat when leaving the currently open chat', async () => {
    const isOpenChat = vi.fn(() => true);
    const leaveOpenChat = vi.fn();
    const leave = vi.fn().mockResolvedValue(undefined);
    const confirm = vi.fn().mockResolvedValue(true);
    const host = stubChatHost({
      isOpenChat,
      leaveOpenChat,
      confirm,
      chats: {
        userId: 'me',
        leave,
        archived: new Map(),
      } as unknown as ChatsStore,
    });

    confirmLeaveChat(serverId, { ...mockChat, canManage: false }, mockContext, host);
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(confirm).toHaveBeenCalled();
    expect(leave).toHaveBeenCalledWith(serverId, 'test-room');
    expect(isOpenChat).toHaveBeenCalledWith('test-room');
    expect(leaveOpenChat).toHaveBeenCalledWith('test-room');
  });

  it('does not call leaveOpenChat when removing a non-open chat', async () => {
    const isOpenChat = vi.fn(() => false);
    const leaveOpenChat = vi.fn();
    const archive = vi.fn().mockResolvedValue(undefined);
    const host = stubChatHost({
      isOpenChat,
      leaveOpenChat,
      chats: {
        userId: 'me',
        archive,
        archived: new Map(),
      } as unknown as ChatsStore,
    });

    const actions = chatActions(serverId, mockChat, mockContext, host);
    const archiveAction = actions.find((a) => a.key === 'archive');
    archiveAction!.run();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(archive).toHaveBeenCalledWith(serverId, 'test-room');
    expect(isOpenChat).toHaveBeenCalledWith('test-room');
    expect(leaveOpenChat).not.toHaveBeenCalled();
  });

  it('offers no Leave room on a direct chat with the viewer’s own agent, and keeps it elsewhere', () => {
    const host = stubChatHost({
      chats: { userId: 'me', archived: new Map() } as unknown as ChatsStore,
    });
    const keys = (chat: ChatSummary) =>
      chatActions(serverId, chat, mockContext, host).map((action) => action.key);

    expect(keys({ ...mockChat, ownsAgent: true })).toEqual(['rename', 'archive', 'delete']);
    expect(keys({ ...mockChat, ownsAgent: false })).toContain('leave');
    expect(keys({ ...mockChat, channelType: 'group', ownsAgent: true })).toContain('leave');
  });
});
