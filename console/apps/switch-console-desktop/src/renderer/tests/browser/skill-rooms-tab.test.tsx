/**
 * The skill page's Rooms tab in Console: a room's name opens that room on its
 * Resources tab, where its skills are.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';

const openRoom = vi.hoisted(() => vi.fn(async () => {}));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: vi.fn() },
  rpc: {
    workspaces: {
      listSkillRoomCandidates: vi.fn(async () => []),
      getSkillLimits: vi.fn(async () => ({ maxSkillsPerRoom: 16 })),
    },
  },
}));
vi.mock('@renderer/features/switch-rooms/open-room', () => ({ openRoom }));

import { SkillAgentsPanel } from '@switch-console/chat-ui/components/skill-page-layout';
import { useConsoleSkillRoomsTab } from '@renderer/features/library/skill-rooms';
import { roomTabStore } from '@renderer/features/switch-rooms/room-tab-store';
import type { LibrarySkillDetail } from '@shared/core/switch-servers/skills';

const SKILL = {
  id: 'sk-1',
  title: 'Postmortem',
  slug: 'postmortem',
  readVisibility: 'public',
  hasScripts: false,
  kept: null,
  hiddenBySharingOff: false,
  rooms: [
    {
      id: 'room-9',
      name: 'incidents',
      bridge: null,
      agents_count: 2,
      can_detach: false,
      needs_update: false,
    },
  ],
} as unknown as LibrarySkillDetail;

function Page() {
  const roomsTab = useConsoleSkillRoomsTab('ws-1', SKILL);
  return (
    <SkillAgentsPanel
      agents={[]}
      canAttach={false}
      onOpenAttach={() => {}}
      emptyText=""
      serverId={null}
      vocabulary="machine"
      marks={{ AgentAvatar: () => null, useAgentAccent: () => null }}
      roomsTab={roomsTab}
    />
  );
}

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

describe('the skill page’s Rooms tab', () => {
  it('opens a room on its Resources tab', async () => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await act(async () =>
      root!.render(
        <QueryClientProvider client={client}>
          <Page />
        </QueryClientProvider>
      )
    );
    const tab = [...container.querySelectorAll('button')].find((b) =>
      b.textContent?.includes('Rooms (1)')
    )!;
    await act(async () => tab.click());
    const name = [...container.querySelectorAll('button')].find(
      (b) => b.textContent === '#incidents'
    )!;
    await act(async () => name.click());
    expect(openRoom).toHaveBeenCalledWith('room-9');
    expect(roomTabStore.tabFor('room-9', 'chat')).toBe('resources');
  });
});
