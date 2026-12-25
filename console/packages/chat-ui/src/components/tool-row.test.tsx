import type { ChatActivityItem } from '@switch-console/switch-client/contracts/activity';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { ChatHostProvider } from '../host';
import { stubChatHost } from '../testing';
import { ToolRow } from './tool-row';

function crossRoomItem(
  targetRoomId: string,
  title = 'mcp__switch__post_message'
): ChatActivityItem {
  return {
    agentId: 'agent-1',
    sessionId: 'sess-1',
    turnId: 'turn-1',
    itemId: 'item-1',
    kind: 'tool-activity',
    revision: 1,
    status: 'completed',
    title,
    text: '',
    commandId: null,
    roomId: 'room-a',
    threadId: null,
    messageId: 'msg-1',
    subagent: false,
    delivery: null,
    targetRoomId,
    occurredAt: '2026-12-21T00:00:00Z',
    createdAt: '2026-12-21T00:00:00Z',
    updatedAt: '2026-12-21T00:00:00Z',
  };
}

describe('ToolRow cross-room room name lookup', () => {
  afterEach(cleanup);

  it('uses host.roomName for bridged rooms not present in host.chats, and falls back to another room', () => {
    const rooms = new Map([['room-mm', 'town-square']]);
    const host = stubChatHost({
      chats: { chat: () => undefined } as never,
      roomName: (id) => rooms.get(id) ?? null,
    });

    const { rerender } = render(
      <ChatHostProvider host={host}>
        <ToolRow item={crossRoomItem('room-mm')} state="done" detail={null} serverId="srv-1" />
      </ChatHostProvider>
    );
    expect(screen.getByText('Switch: posted in town-square')).toBeTruthy();

    rerender(
      <ChatHostProvider host={host}>
        <ToolRow
          item={crossRoomItem('room-mm', 'mcp__switch__send_attachment')}
          state="done"
          detail={null}
          serverId="srv-1"
        />
      </ChatHostProvider>
    );
    expect(screen.getByText('Switch: sent an attachment to town-square')).toBeTruthy();

    rerender(
      <ChatHostProvider host={host}>
        <ToolRow item={crossRoomItem('room-unknown')} state="done" detail={null} serverId="srv-1" />
      </ChatHostProvider>
    );
    expect(screen.getByText('Switch: posted in another room')).toBeTruthy();
  });

  it('uses turnRoomId when item.roomId is null', () => {
    const rooms = new Map([['room-mm', 'town-square']]);
    const host = stubChatHost({
      chats: { chat: () => undefined } as never,
      roomName: (id) => rooms.get(id) ?? null,
    });
    const item = { ...crossRoomItem('room-mm'), roomId: null };
    render(
      <ChatHostProvider host={host}>
        <ToolRow item={item} turnRoomId="room-a" state="done" detail={null} serverId="srv-1" />
      </ChatHostProvider>
    );
    expect(screen.getByText('Switch: posted in town-square')).toBeTruthy();
  });
});

describe('ToolRow in a room that shows only status', () => {
  afterEach(cleanup);

  it('reads Working…, whatever the host knows of the call, and names no other room', () => {
    const host = stubChatHost({
      chats: { chat: () => undefined } as never,
      roomName: () => 'deal-desk',
    });
    const item = { ...crossRoomItem('room-internal'), title: 'Working…', blanked: true };
    const { container } = render(
      <ChatHostProvider host={host}>
        <ToolRow
          item={item}
          state="done"
          detail={{
            itemId: 'item-1',
            toolName: 'mcp__salesforce__sf',
            type: 'mcp_tool_call',
            input: { query: 'open deals' },
            output: '3 open opportunities',
            exitCode: null,
            truncated: false,
          }}
          serverId="srv-1"
        />
      </ChatHostProvider>
    );
    expect(screen.getByText('Working…')).toBeTruthy();
    expect(container.textContent).not.toContain('salesforce');
    expect(container.textContent).not.toContain('deal-desk');
    expect(container.querySelector('button')).toBeNull();
  });
});
