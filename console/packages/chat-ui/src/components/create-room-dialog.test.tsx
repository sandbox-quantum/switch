import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ChatHost } from '../host';
import { Dialog, DialogContent } from '../primitives/dialog';
import { withChatHost } from '../testing';
import { CreateRoomDialog, type CreateRoomHost } from './create-room-dialog';

function loaded<T>(data: T) {
  return { data, isLoading: false, isError: false, error: null };
}

const helper = { kind: 'agent', id: 'a1', name: 'helper', iconUrl: null, detail: 'Agent' } as const;

const roomHost: CreateRoomHost = {
  serverId: 's1',
  workspaceId: 'w1',
  hasServer: true,
  myUserId: 'me',
  administers: false,
  consoleOffered: true,
  appName: 'Switch',
  bridges: loaded([]),
  roster: loaded([]),
  identities: [],
  groups: loaded([]),
  useAgents: () => ({
    offered: [helper],
    all: [{ id: 'a1', name: 'helper' }],
    loading: false,
    loaded: true,
    error: null,
    inviteError: null,
  }),
  useBridgePeople: () => loaded([]),
  fetchBridgePeople: async () => [],
  createChat: vi.fn(async () => 'r1'),
  createRoom: vi.fn(async () => ({ kind: 'created' as const, room: { id: 'r1' } })),
  setCloseGuard: () => {},
  marks: { AgentAvatar: () => null, useAgentAccent: () => null },
  MessagingAppSelector: () => null,
  ConfirmButton: ({ children, ...props }: { children: ReactNode }) => (
    <button {...props}>{children}</button>
  ),
};

function show(onClose: () => void, chatHost: Partial<ChatHost> | null) {
  const dialog = (
    <Dialog open>
      <DialogContent>
        <CreateRoomDialog
          host={roomHost}
          startingAgentId="a1"
          onSuccess={() => {}}
          onClose={onClose}
        />
      </DialogContent>
    </Dialog>
  );
  render(chatHost ? withChatHost(dialog, chatHost) : dialog);
}

describe('CreateRoomDialog', () => {
  afterEach(cleanup);

  it('hands what was filled in to switch-buddy from beside the close button, closing first', () => {
    const order: string[] = [];
    const ask = vi.fn((text: string) => order.push(`ask: ${text}`));
    show(() => order.push('close'), {
      useAskBuddy: (serverId) => (serverId === 's1' ? ask : null),
    });
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'launch' } });
    fireEvent.change(screen.getByPlaceholderText('What this room is for'), {
      target: { value: 'Planning the launch' },
    });
    const askButton = screen.getByRole('button', { name: 'Ask switch-buddy' });
    expect(askButton.nextElementSibling?.getAttribute('data-slot')).toBe('dialog-close');
    fireEvent.click(askButton);

    expect(order).toEqual([
      'close',
      "ask: Help me set up a new room.\nName: launch\nWho should be in it: helper\nWhat it's for: Planning the launch",
    ]);
    expect(roomHost.createChat).not.toHaveBeenCalled();
  });

  it('offers switch-buddy only where the app has chats and the person has one', () => {
    show(() => {}, null);
    expect(screen.queryByRole('button', { name: 'Ask switch-buddy' })).toBeNull();
    cleanup();
    show(() => {}, { useAskBuddy: () => null });
    expect(screen.queryByRole('button', { name: 'Ask switch-buddy' })).toBeNull();
  });
});
