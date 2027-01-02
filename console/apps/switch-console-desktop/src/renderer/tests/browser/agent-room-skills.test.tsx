/**
 * Browser tests for the managed agent Skills tab "From rooms" section.
 *
 * Verifies per-room "Only in #room" grouping, exact Console ("machine") status
 * copy (including unknown-status fallback, all statuses, "Yours" vs "By <name>"
 * vs "By a former member"), Manage in room navigation, empty/error/Retry,
 * 404 "Agent not found" showing an error, and older-server 404 hiding cleanly
 * without flashing headings.
 */
import { OVER_COUNT_TEXT } from '@switch-console/chat-ui/model/room-skills';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { userEvent } from 'vitest/browser';
import type { LibraryAgentRoomSkills, RoomSkillStatus } from '@shared/core/switch-servers/skills';
import { RpcError } from '@shared/lib/ipc/rpc-error';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const rpcMock = vi.hoisted(() => ({
  listSkills: vi.fn(),
  listAgentSkills: vi.fn(),
  listAgentRoomSkills: vi.fn(),
  attachAgentSkill: vi.fn(),
  detachAgentSkill: vi.fn(),
  duplicateSkill: vi.fn(),
  getSkillSharingSetting: vi.fn(),
  listSkillRemovalNotices: vi.fn(),
  dismissSkillRemovalNotice: vi.fn(),
}));
const navigate = vi.hoisted(() => vi.fn());
const openRoomMock = vi.hoisted(() => vi.fn());
const setTabMock = vi.hoisted(() => vi.fn());
const viewerUserId = vi.hoisted(() => ({ value: 'u1' as string | null }));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { workspaces: rpcMock },
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate }),
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: () => vi.fn(),
}));
vi.mock('@renderer/features/switch-rooms/open-room', () => ({
  openRoom: openRoomMock,
}));
vi.mock('@renderer/features/switch-rooms/room-tab-store', () => ({
  roomTabStore: { setTab: setTabMock },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    statusFor: () => (viewerUserId.value ? { user: { id: viewerUserId.value } } : null),
  },
}));

import { AgentSkillsTab } from '@renderer/features/managed-agents/agent-skills-tab';

const ROOM_SKILLS: LibraryAgentRoomSkills[] = [
  {
    roomId: 'r-inc',
    roomName: 'incident-response',
    bridge: 'Slack',
    skills: [
      {
        id: 'sk-1',
        name: 'incident-runbook',
        slug: 'incident-runbook',
        title: 'Incident Runbook',
        description: 'Triage checklist.',
        owner: { id: 'u2', name: 'Maya Chen' },
        shared: true,
        onlyOwnerAgents: false,
        hasScripts: true,
        status: 'sent',
      },
      {
        id: 'sk-2',
        name: 'repo-health',
        slug: 'repo-health',
        title: 'Repo Health',
        description: 'Audit repos.',
        owner: { id: 'u1', name: 'Ada Lovelace' },
        shared: false,
        onlyOwnerAgents: true,
        hasScripts: false,
        status: 'own_skill_same_name',
      },
      {
        id: 'sk-3',
        name: 'ops-helper',
        slug: 'ops-helper',
        title: 'Ops Helper',
        description: 'Needs update.',
        owner: { id: 'u3', name: null },
        shared: true,
        onlyOwnerAgents: false,
        hasScripts: false,
        status: 'device_needs_update',
      },
      {
        id: 'sk-4',
        name: 'broken-load',
        slug: 'broken-load',
        title: 'Broken Load',
        description: 'Could not load.',
        owner: { id: 'u2', name: 'Maya Chen' },
        shared: true,
        onlyOwnerAgents: false,
        hasScripts: false,
        status: 'device_problem',
      },
    ],
  },
  {
    roomId: 'r-old',
    roomName: 'archive-triage',
    bridge: null,
    skills: [
      {
        id: 'sk-5',
        name: 'legacy-notes',
        slug: 'legacy-notes',
        title: 'Legacy Notes',
        description: 'Old room.',
        owner: { id: 'u2', name: 'Maya Chen' },
        shared: true,
        onlyOwnerAgents: false,
        hasScripts: false,
        status: 'over_count',
      },
    ],
  },
];

let container: HTMLDivElement;
let root: Root;

function renderTab() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  act(() => {
    root.render(
      <QueryClientProvider client={client}>
        <AgentSkillsTab serverId="srv" workspaceId="ws" agentId="a1" agentName="Scout" sharing />
      </QueryClientProvider>
    );
  });
}

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  vi.clearAllMocks();
  viewerUserId.value = 'u1';
  rpcMock.listSkills.mockResolvedValue([]);
  rpcMock.listAgentSkills.mockResolvedValue([]);
  rpcMock.getSkillSharingSetting.mockResolvedValue({ membersCanShareSkills: true });
  rpcMock.listSkillRemovalNotices.mockResolvedValue([]);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('AgentSkillsTab — From rooms', () => {
  it('groups room skills into Only in #room cards with machine wording, owner labels, and navigation', async () => {
    rpcMock.listAgentRoomSkills.mockResolvedValue(ROOM_SKILLS);
    renderTab();

    await vi.waitFor(() => {
      expect(container.textContent).toContain('Only in #incident-response');
    });
    expect(container.textContent).toContain('Attached to this agent');
    expect(container.textContent).toContain('From rooms');
    expect(container.textContent).toContain('Sent to the agent');
    expect(container.textContent).toContain('Not sent · agent’s own skill wins');
    expect(container.textContent).toContain(
      'Not sent in #incident-response because Scout has its own repo-health skill attached above.'
    );
    expect(container.textContent).toContain('Only your agents');
    expect(container.textContent).toContain('Yours · Audit repos.');
    expect(container.textContent).toContain('By Maya Chen · includes scripts · Triage checklist.');
    expect(container.textContent).toContain('By a former member · Needs update.');
    expect(container.textContent).toContain('Needs a machine update');
    expect(container.textContent).toContain('Not sent · couldn’t be loaded on the machine');
    expect(container.textContent).toContain(OVER_COUNT_TEXT);

    // Manage in room opens the room directly on the Resources tab.
    const manageButtons = Array.from(container.querySelectorAll('button')).filter((b) =>
      b.textContent?.includes('Manage in room')
    );
    await userEvent.click(manageButtons[0]!);
    expect(setTabMock).toHaveBeenCalledWith('r-inc', 'resources');
    expect(openRoomMock).toHaveBeenCalledWith('r-inc');

    // Clicking a skill row navigates to its Library skill page.
    const openSkillBtn = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Open Incident Runbook"]'
    )!;
    await userEvent.click(openSkillBtn);
    expect(navigate).toHaveBeenCalledWith('library', {
      serverId: 'srv',
      kind: 'skills',
      skillId: 'sk-1',
    });
  });

  it('covers remaining statuses and falls back to neutral "Not sent" for an unknown status', async () => {
    rpcMock.listAgentRoomSkills.mockResolvedValue([
      {
        roomId: 'r-edge',
        roomName: 'edge-cases',
        bridge: null,
        skills: [
          {
            id: 'sk-room-clash',
            name: 'dup-slug',
            slug: 'dup-slug',
            title: 'Dup Slug',
            description: 'Clashed in room.',
            owner: { id: 'u2', name: 'Maya Chen' },
            shared: true,
            onlyOwnerAgents: false,
            hasScripts: false,
            status: 'room_skill_same_name',
          },
          {
            id: 'sk-unavail',
            name: 'corrupt',
            slug: 'corrupt',
            title: 'Corrupt Skill',
            description: 'Missing file.',
            owner: { id: 'u2', name: 'Maya Chen' },
            shared: true,
            onlyOwnerAgents: false,
            hasScripts: false,
            status: 'skill_unavailable',
          },
          {
            id: 'sk-index',
            name: 'index-only',
            slug: 'index-only',
            title: 'Index Only',
            description: 'On demand.',
            owner: { id: 'u2', name: 'Maya Chen' },
            shared: true,
            onlyOwnerAgents: false,
            hasScripts: false,
            status: 'index_only',
          },
          {
            id: 'sk-no-access',
            name: 'restricted',
            slug: 'restricted',
            title: 'Restricted Skill',
            description: 'No access.',
            owner: { id: 'u2', name: 'Maya Chen' },
            shared: false,
            onlyOwnerAgents: false,
            hasScripts: false,
            status: 'owner_cannot_use',
          },
          {
            id: 'sk-future',
            name: 'future-status',
            slug: 'future-status',
            title: 'Future Status Skill',
            description: 'Newer server status.',
            owner: { id: 'u2', name: 'Maya Chen' },
            shared: true,
            onlyOwnerAgents: false,
            hasScripts: false,
            status: 'some_future_status' as unknown as RoomSkillStatus,
          },
        ],
      },
    ]);
    renderTab();

    await vi.waitFor(() => {
      expect(container.textContent).toContain('Only in #edge-cases');
    });
    expect(container.textContent).toContain('Not sent · same name in room');
    expect(container.textContent).toContain(
      'Not sent in #edge-cases because another skill named dup-slug was attached there earlier.'
    );
    expect(container.textContent).toContain('Not sent · couldn’t be loaded');
    expect(container.textContent).toContain(
      "Not sent: this skill couldn't be loaded. Its owner can open it to fix it."
    );
    expect(container.textContent).toContain('Available via read_skill');
    expect(container.textContent).toContain('Not sent · owner can’t access');
    const futureRow = container.querySelector('[data-agent-room-skill="some_future_status"]');
    expect(futureRow?.textContent).toContain('Future Status Skill');
    expect(futureRow?.textContent).toContain('Not sent');
  });

  it('shows empty state when no rooms have skills', async () => {
    rpcMock.listAgentRoomSkills.mockResolvedValue([]);
    renderTab();

    await vi.waitFor(() => {
      expect(container.textContent).toContain('None of Scout’s rooms have skills attached yet.');
    });
  });

  it('shows error with Retry on 404 Agent not found and keeps From rooms visible while Retry is in flight', async () => {
    let resolveRetry!: (rooms: LibraryAgentRoomSkills[]) => void;
    rpcMock.listAgentRoomSkills
      .mockRejectedValueOnce(
        new RpcError({
          __switchConsoleRpcError: true,
          code: 'GatewayError',
          message: 'Agent not found',
          data: { status: 404, detail: 'Agent not found' },
        })
      )
      .mockImplementationOnce(
        () =>
          new Promise<LibraryAgentRoomSkills[]>((resolve) => {
            resolveRetry = resolve;
          })
      );
    renderTab();

    await vi.waitFor(() => {
      expect(container.textContent).toContain('From rooms');
      expect(container.textContent).toContain('Agent not found');
    });
    expect(container.textContent).not.toContain('None of Scout’s rooms');

    const retryBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Retry'
    )!;
    await userEvent.click(retryBtn);

    // While Retry is held open, From rooms stays visible and shows the loading line.
    await vi.waitFor(() => {
      expect(container.textContent).toContain('From rooms');
      expect(container.textContent).toContain('Loading room skills…');
    });

    await act(async () => {
      resolveRetry([]);
    });
    await vi.waitFor(() => {
      expect(container.textContent).toContain('None of Scout’s rooms have skills attached yet.');
    });
  });

  it('hides headings until room-skills settles and hides From rooms on older-server 404', async () => {
    let rejectRoomSkills!: (err: unknown) => void;
    rpcMock.listAgentRoomSkills.mockReturnValue(
      new Promise((_, reject) => {
        rejectRoomSkills = reject;
      })
    );
    renderTab();

    // While the room-skills request is still pending, neither heading flashes.
    await vi.waitFor(() => {
      expect(container.textContent).toContain('No skills attached yet.');
    });
    expect(container.textContent).not.toContain('Attached to this agent');
    expect(container.textContent).not.toContain('From rooms');

    await act(async () => {
      rejectRoomSkills(
        new RpcError({
          __switchConsoleRpcError: true,
          code: 'GatewayError',
          message: 'Not Found',
          data: { status: 404, detail: 'Not Found' },
        })
      );
    });
    await vi.waitFor(() => {
      expect(rpcMock.listAgentRoomSkills).toHaveBeenCalledTimes(1);
    });
    expect(container.textContent).not.toContain('Attached to this agent');
    expect(container.textContent).not.toContain('From rooms');
  });
});
