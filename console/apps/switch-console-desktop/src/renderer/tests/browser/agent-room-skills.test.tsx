/**
 * Agent Skills tab — "From rooms" section in Switch Console:
 * grouped per room ("Only in #room" cards), machine wording, every status,
 * Manage in room navigation, error retry, empty state, and older-server 404 hide.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { userEvent } from 'vitest/browser';
import type { LibraryAgentRoomSkills } from '@shared/core/switch-servers/skills';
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
  getSkillSharingSetting: vi.fn(),
  listSkillRemovalNotices: vi.fn(),
  dismissSkillRemovalNotice: vi.fn(),
}));
const navigate = vi.hoisted(() => vi.fn());
const openRoomMock = vi.hoisted(() => vi.fn(async () => {}));
const setTabMock = vi.hoisted(() => vi.fn());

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

import { AgentSkillsTab } from '@renderer/features/managed-agents/agent-skills-tab';

const ROOMS: LibraryAgentRoomSkills[] = [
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
        description: 'Ops scripts.',
        owner: { id: 'u2', name: 'Maya Chen' },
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
        description: 'Cannot load on machine.',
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
    roomName: 'old-archive-candidates',
    bridge: null,
    skills: [
      {
        id: 'sk-5',
        name: 'legacy-notes',
        slug: 'legacy-notes',
        title: 'Legacy Notes',
        description: 'Older room past 1,000 cap.',
        owner: { id: 'u1', name: 'Ada Lovelace' },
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
  it('groups room skills into Only in #room cards with machine wording and navigation', async () => {
    rpcMock.listAgentRoomSkills.mockResolvedValue(ROOMS);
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
    expect(container.textContent).toContain('Needs a machine update');
    expect(container.textContent).toContain('Not sent · couldn’t be loaded on the machine');
    expect(container.textContent).toContain('includes scripts');
    expect(container.textContent).toContain(
      'Not sent: this agent is in more than 1,000 rooms with skills, and this is one of the least recently used.'
    );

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

  it('shows empty state when no rooms have skills', async () => {
    rpcMock.listAgentRoomSkills.mockResolvedValue([]);
    renderTab();

    await vi.waitFor(() => {
      expect(container.textContent).toContain('None of Scout’s rooms have skills attached yet.');
    });
  });

  it('shows error with Retry instead of empty on load failure', async () => {
    rpcMock.listAgentRoomSkills
      .mockRejectedValueOnce(new Error('Server unavailable'))
      .mockResolvedValueOnce([]);
    renderTab();

    await vi.waitFor(() => {
      expect(container.textContent).toContain('Server unavailable');
    });
    expect(container.textContent).not.toContain('None of Scout’s rooms');

    const retryBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Retry'
    )!;
    await userEvent.click(retryBtn);
    await vi.waitFor(() => {
      expect(container.textContent).toContain('None of Scout’s rooms have skills attached yet.');
    });
  });

  it('hides From rooms cleanly against an older server returning 404', async () => {
    rpcMock.listAgentRoomSkills.mockRejectedValue(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'GatewayError',
        message: 'Not Found',
        data: { status: 404, detail: 'Not Found' },
      })
    );
    renderTab();

    await vi.waitFor(() => {
      expect(rpcMock.listAgentRoomSkills).toHaveBeenCalled();
    });
    await new Promise((r) => setTimeout(r, 30));
    expect(container.textContent).not.toContain('From rooms');
  });
});
