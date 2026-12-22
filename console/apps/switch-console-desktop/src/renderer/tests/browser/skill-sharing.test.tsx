/**
 * Skills that are shared with the workspace: the owner's page locks the short
 * name and asks before the skill's reach changes, someone else's skill is only
 * read, and an agent's Skills section treats a kept copy as the one thing that
 * can't be attached again.
 */
import { DEFAULT_SKILL_LIMITS } from '@switch-console/chat-ui/model/skill-files';
import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { observable, runInAction } from 'mobx';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { userEvent } from 'vitest/browser';
import type { ConfirmActionDialogArgs } from '@renderer/lib/components/confirm-action-dialog';
import type { LibrarySkillDetail } from '@shared/core/switch-servers/skills';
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
  getSkillLimits: vi.fn(),
  getSkill: vi.fn(),
  updateSkill: vi.fn(),
  listSkills: vi.fn(),
  listAgentSkills: vi.fn(),
  listAgentRoomSkills: vi.fn(),
  shareSkill: vi.fn(),
  unshareSkill: vi.fn(),
  duplicateSkill: vi.fn(),
  attachAgentSkill: vi.fn(),
  detachAgentSkill: vi.fn(),
  getSkillSharingSetting: vi.fn(),
  listSkillRemovalNotices: vi.fn(),
  previewSkillRemoval: vi.fn(),
  removeSkillFromWorkspace: vi.fn(),
  dismissSkillRemovalNotice: vi.fn(),
  deleteSkill: vi.fn(),
}));
const workspaceAdmin = vi.hoisted(() => ({ value: false }));
const activeWorkspaceId = vi.hoisted(() => ({ value: 'ws' as string | null }));
const showModal = vi.hoisted(() => vi.fn());
const navBox = vi.hoisted(() => ({
  current: null as { params: Record<string, unknown> } | null,
}));
const navigate = vi.hoisted(() =>
  vi.fn((viewId: string, params?: Record<string, unknown>) => {
    if (viewId === 'library' && params && navBox.current) {
      runInAction(() => {
        navBox.current!.params = params;
      });
    }
  })
);
const toastMock = vi.hoisted(() => vi.fn());

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { workspaces: rpcMock },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  administersWorkspaceInScope: () => workspaceAdmin.value,
  passesTenantAdminInScope: () => workspaceAdmin.value,
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate }),
  useParams: () => ({ params: navBox.current ? navBox.current.params : {} }),
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: () => ({ skills: true }),
}));
vi.mock('@renderer/lib/hooks/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: 'emlight' }),
}));
vi.mock('@renderer/features/switch-rooms/open-room', () => ({ openRoom: async () => {} }));
vi.mock('@renderer/features/switch-servers/use-listed-rooms', () => ({
  useReadableRoomsInWorkspace: () => [],
}));
vi.mock('@renderer/features/switch-servers/switch-rooms-store', () => ({
  switchRoomsStore: {
    roomPermissions: () => ({ canWrite: true, canManage: true, canUnlink: true }),
  },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    idOnServerInScope: () => activeWorkspaceId.value,
    onServerInScope: () => null,
    serverIdFor: () => 'srv',
    get activeId() {
      return activeWorkspaceId.value;
    },
  },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    servers: [{ id: 'srv', name: 'Server', managed: false }],
    isConnected: () => true,
    isUnreachable: () => false,
    statusFor: () => ({
      connected: true,
      user: {
        id: 'me',
        server: {
          contracts: { 'gateway-api': { speaks: 20, accepts: 1 } },
        },
      },
    }),
  },
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: (id: string) => (args: unknown) => showModal(id, args),
  showModal: vi.fn(),
}));
vi.mock('@renderer/lib/modal/use-close-guard', () => ({ useCloseGuard: () => {} }));
vi.mock('@renderer/lib/hooks/use-toast', () => ({ toast: toastMock }));
const managedAgents = vi.hoisted(() => ({ list: [] as unknown[] }));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ data: managedAgents.list, isPending: false, isError: false }),
}));

import { libraryView } from '@renderer/features/library/library-view';
import { AttachSkillModal } from '@renderer/features/library/skill-attach-dialog';
import { SkillsPanel } from '@renderer/features/library/skills-panel';
import { AgentSkillsTab } from '@renderer/features/managed-agents/agent-skills-tab';

function skill(over: Partial<LibrarySkillDetail> = {}): LibrarySkillDetail {
  return {
    id: 'sk-1',
    slug: 'release-notes',
    title: 'Release notes',
    description: 'Writes release notes.',
    ownerId: 'me',
    ownerName: 'Me',
    ownerInWorkspace: true,
    readVisibility: 'public',
    canEdit: true,
    hasScripts: false,
    attachedAgentsCount: 0,
    othersAgentsCount: 0,
    othersPeopleCount: 0,
    kept: null,
    hiddenBySharingOff: false,
    fileCount: 1,
    sourceKind: null,
    importedAt: null,
    createdAt: '2026-12-01T00:00:00Z',
    updatedAt: '2026-12-10T00:00:00Z',
    content: '---\nname: release-notes\ndescription: Writes release notes.\n---\n\n# Notes\n',
    files: {},
    attachedAgents: [],
    editedSinceImport: false,
    ...over,
  };
}

const theirs = (over: Partial<LibrarySkillDetail> = {}) =>
  skill({
    id: 'sk-ada',
    ownerId: 'ada',
    ownerName: 'Ada Lovelace',
    canEdit: false,
    othersAgentsCount: null,
    othersPeopleCount: null,
    ...over,
  });

const keptCopy = (over: Partial<LibrarySkillDetail> = {}) =>
  theirs({
    id: 'sk-kept',
    slug: 'triage',
    title: 'Triage',
    readVisibility: 'private',
    attachedAgentsCount: 1,
    kept: {
      ownerName: 'Ada Lovelace',
      ownerInWorkspace: true,
      keptAt: '2026-12-11T00:00:00Z',
      reason: 'unshared',
    },
    ...over,
  });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.clearAllMocks();
  navBox.current = null;
  rpcMock.getSkillLimits.mockResolvedValue(DEFAULT_SKILL_LIMITS);
  rpcMock.listAgentRoomSkills.mockResolvedValue([]);
  rpcMock.listSkills.mockResolvedValue([]);
  rpcMock.getSkillSharingSetting.mockResolvedValue({ membersCanShareSkills: true });
  rpcMock.listSkillRemovalNotices.mockResolvedValue([]);
  workspaceAdmin.value = false;
  activeWorkspaceId.value = 'ws';
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => {
    root.unmount();
  });
  container.remove();
});

async function mount(node: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => {
    root.render(<QueryClientProvider client={qc}>{node}</QueryClientProvider>);
  });
  await act(async () => {});
}

const page = (skillId: string) => (
  <SkillsPanel serverId="srv" workspaceId="ws" skillId={skillId} createNonce={0} sharing />
);

function button(label: RegExp | string): HTMLButtonElement | undefined {
  return Array.from(container.querySelectorAll('button')).find((b) =>
    typeof label === 'string'
      ? (b.getAttribute('aria-label') ?? b.textContent?.trim()) === label
      : label.test(b.textContent ?? '')
  );
}

const field = (label: string) =>
  Array.from(container.querySelectorAll('label'))
    .find((l) => l.textContent?.startsWith(label))
    ?.querySelector('input') as HTMLInputElement;

/** The question the last confirm dialog asked. */
const asked = () => showModal.mock.lastCall?.[1] as ConfirmActionDialogArgs;

const setInputValue = async (el: HTMLInputElement | HTMLTextAreaElement, value: string) => {
  const proto =
    el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  await act(async () => {
    setter?.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  });
};

describe('a shared skill', () => {
  it('locks the short name for its owner, and asks before it stops reaching other people', async () => {
    rpcMock.getSkill.mockResolvedValue(skill({ othersAgentsCount: 3, othersPeopleCount: 2 }));
    const madePrivate = skill({
      readVisibility: 'private',
      othersAgentsCount: 0,
      othersPeopleCount: 0,
    });
    rpcMock.unshareSkill.mockImplementation(async () => {
      rpcMock.getSkill.mockResolvedValue(madePrivate);
      return madePrivate;
    });
    await mount(page('sk-1'));

    expect(field('Short name').readOnly).toBe(true);
    // It has no scripts, so the callout doesn't speak of any.
    expect(container.textContent).toContain('Changes you save reach their agents too.');
    expect(container.textContent).toContain('3 agents of 2 people');

    await act(async () => button('Private')?.click());
    // Nothing changes until the person answers.
    expect(rpcMock.unshareSkill).not.toHaveBeenCalled();
    expect(showModal.mock.lastCall?.[0]).toBe('confirmActionModal');
    expect(asked().title).toBe('Make "Release notes" private?');

    await act(async () => asked().run?.());
    expect(rpcMock.unshareSkill).toHaveBeenCalledWith({ workspaceId: 'ws', skillId: 'sk-1' });
    expect(field('Short name').readOnly).toBe(false);
    expect(container.textContent).not.toContain('Changes you save reach their agents too');
  });

  it('makes a skill nobody else has private without asking', async () => {
    rpcMock.getSkill.mockResolvedValue(skill());
    rpcMock.unshareSkill.mockResolvedValue(skill({ readVisibility: 'private' }));
    await mount(page('sk-1'));

    await act(async () => button('Private')?.click());
    expect(showModal).not.toHaveBeenCalled();
    expect(rpcMock.unshareSkill).toHaveBeenCalledTimes(1);
  });

  it("shows someone else's skill to read, attach and duplicate, never to change", async () => {
    rpcMock.getSkill.mockResolvedValue(
      theirs({ hasScripts: true, files: { 'run.sh': 'echo' }, deliveryWarning: 'Fix and save.' })
    );
    await mount(page('sk-ada'));

    expect(button(/Save changes/)).toBeUndefined();
    expect(button(/Delete skill/)).toBeUndefined();
    expect(container.querySelector('textarea')?.readOnly).toBe(true);
    expect(container.textContent).toContain('Only Ada Lovelace can change this skill.');
    expect(container.textContent).toContain(
      "Includes scripts that run on agents it's attached to."
    );
    expect(button(/Duplicate to my Library/)).toBeDefined();
    // The server's sentence is for the owner. A reader is told who can fix it.
    expect(container.textContent).toContain('Its owner needs to fix it.');
    expect(container.textContent).not.toContain('Fix and save.');

    await act(async () => button(/Attach to agent/)?.click());
    expect(showModal.mock.lastCall?.[0]).toBe('attachSkillModal');
  });

  it('says a skill that stopped being shared is not available, without asking again', async () => {
    rpcMock.getSkill.mockRejectedValue(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'GatewayError',
        message: 'Skill not found',
        data: { status: 404, detail: 'Skill not found' },
      })
    );
    // The app's own client retries; a skill that is gone must not be asked for again.
    const qc = new QueryClient();
    await act(async () => {
      root.render(<QueryClientProvider client={qc}>{page('sk-ada')}</QueryClientProvider>);
    });
    await act(async () => {});

    expect(container.textContent).toContain(
      "This skill isn't available. Its owner may have stopped sharing it."
    );
    expect(rpcMock.getSkill).toHaveBeenCalledTimes(1);
  });

  it('leaves a kept copy to duplicate, and leads back to the agent it was opened from', async () => {
    rpcMock.getSkill.mockResolvedValue(keptCopy({ deliveryWarning: 'Fix and save.' }));
    await mount(
      <SkillsPanel
        serverId="srv"
        workspaceId="ws"
        skillId="sk-kept"
        createNonce={0}
        sharing
        fromAgent={{ agentId: 'a1', name: 'Scout' }}
      />
    );

    expect(container.textContent).toContain('No longer updated.');
    expect(container.textContent).toContain('Ada Lovelace stopped sharing this skill');
    expect(container.textContent).toContain(
      "This copy can't reach agents, and nobody can change it. Duplicate it to fix your own."
    );
    expect(button(/Attach to agent/)).toBeUndefined();
    expect(button(/Duplicate to my Library/)).toBeDefined();

    await act(async () => button(/Back to Scout/)?.click());
    expect(navigate).toHaveBeenCalledWith('managedAgent', {
      serverId: 'srv',
      agentId: 'a1',
      name: 'Scout',
      section: 'skills',
    });
  });
});

describe('attaching a shared skill to several agents', () => {
  it('names the agents that got it when it stops being shared partway', async () => {
    const agent = (agentId: string, name: string) => ({
      agentId,
      name,
      displayName: null,
      workspaceId: 'ws',
      canEdit: true,
      controllerSupportsSkills: true,
    });
    managedAgents.list = [agent('a1', 'Scout'), agent('a2', 'Triage')];
    rpcMock.listAgentSkills.mockResolvedValue([]);
    rpcMock.attachAgentSkill.mockResolvedValueOnce(undefined).mockRejectedValueOnce(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'GatewayError',
        message: 'Skill not found',
        data: { status: 404, detail: 'Skill not found' },
      })
    );
    const onSuccess = vi.fn();
    const onClose = vi.fn();
    await mount(
      <Dialog open>
        <AttachSkillModal
          serverId="srv"
          workspaceId="ws"
          skill={theirs({ hasScripts: true })}
          onSuccess={onSuccess}
          onClose={onClose}
        />
      </Dialog>
    );

    expect(container.textContent).toContain('includes scripts');
    expect(container.textContent).toContain('Agents you pick get each update automatically.');

    const input = container.querySelector<HTMLInputElement>('[role="combobox"]');
    expect(input).not.toBeNull();
    for (const name of ['Scout', 'Triage']) {
      await setInputValue(input!, name);
      const opt = Array.from(document.querySelectorAll<HTMLElement>('[role="option"]')).find((el) =>
        el.textContent?.includes(name)
      );
      expect(opt).toBeDefined();
      await act(async () => opt?.click());
    }
    await act(async () => button('Attach to 2 agents')?.click());

    expect(container.textContent).toContain(
      "Attached to Scout before the skill stopped being shared. It keeps a copy, which won't get updates."
    );
    // The page behind hears the skill is gone only once this has been read.
    expect(onSuccess).not.toHaveBeenCalled();
    expect(button('Cancel')).toBeUndefined();
    await act(async () => button('Done')?.click());
    expect(onSuccess).toHaveBeenCalledWith('gone');
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("an agent's Skills section, where skills can be shared", () => {
  const tab = (
    <AgentSkillsTab serverId="srv" workspaceId="ws" agentId="a1" agentName="Scout" sharing />
  );
  const row = (kind: string) =>
    container.querySelector(`[data-agent-skill="${kind}"]`) as HTMLElement;
  const detachIn = (el: HTMLElement) =>
    Array.from(el.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Detach');

  beforeEach(() => {
    rpcMock.listAgentSkills.mockResolvedValue([theirs({ attachedAgentsCount: 1 }), keptCopy()]);
    rpcMock.listSkills.mockResolvedValue([
      skill({ id: 'sk-mine', slug: 'changelog', title: 'Changelog', readVisibility: 'private' }),
      theirs({ attachedAgentsCount: 1 }),
      theirs({ id: 'sk-bob', slug: 'triage', title: 'Triage', ownerName: 'Bob' }),
    ]);
    rpcMock.detachAgentSkill.mockResolvedValue(undefined);
  });

  it("offers your skills and other people's apart, and not a second skill of an attached name", async () => {
    await mount(tab);

    expect(rpcMock.listSkills).toHaveBeenCalledWith({ workspaceId: 'ws', scope: 'all' });
    const groups = Array.from(container.querySelectorAll('optgroup'));
    expect(groups.map((g) => g.label)).toEqual(['Your skills', 'Shared in the workspace']);
    const options = Array.from(groups[1]?.querySelectorAll('option') ?? []);
    // The one already attached is left out; the kept copy holds the name "triage".
    expect(options.map((o) => [o.textContent, o.disabled])).toEqual([
      ['Triage (triage) · Bob · same name as an attached skill', true],
    ]);
  });

  it("says under a skill that didn't reach the agent's machine why, and what to do", async () => {
    const delivery = (status: string, deviceCode: string | null = null) => ({
      status,
      deviceCode,
    });
    rpcMock.listAgentSkills.mockResolvedValue([
      skill({ id: 'sk-a', delivery: delivery('sent') }),
      skill({
        id: 'sk-b',
        slug: 'big',
        title: 'Big',
        delivery: delivery('device_problem', 'too_large'),
      }),
      skill({ id: 'sk-c', slug: 'odd', title: 'Odd', delivery: delivery('something_newer') }),
    ]);
    await mount(tab);

    const lines = Array.from(container.querySelectorAll('[data-skill-delivery]'));
    expect(lines.map((line) => line.textContent)).toEqual([
      'Not loaded: this skill is larger than this machine can take. Update Switch on this machine.',
    ]);
  });

  it("says what the machine said of the agent's skills, with none attached", async () => {
    rpcMock.listAgentSkills.mockResolvedValue([]);
    await mount(
      <AgentSkillsTab
        serverId="srv"
        workspaceId="ws"
        agentId="a1"
        agentName="Scout"
        skillsNote="controller_outdated"
        sharing
      />
    );
    expect(container.textContent).toContain(
      "This machine needs an update to load all of this agent's skills."
    );
    expect(container.textContent).toContain('No skills attached yet.');
  });

  it('detaches a shared skill at once, and asks before detaching a kept copy', async () => {
    await mount(tab);

    await act(async () => detachIn(row('shared'))?.click());
    expect(showModal).not.toHaveBeenCalled();
    expect(rpcMock.detachAgentSkill).toHaveBeenCalledWith({
      workspaceId: 'ws',
      agentId: 'a1',
      skillId: 'sk-ada',
    });

    rpcMock.detachAgentSkill.mockClear();
    expect(row('kept').textContent).toContain('No longer updated');
    await act(async () => detachIn(row('kept'))?.click());
    expect(rpcMock.detachAgentSkill).not.toHaveBeenCalled();
    expect(asked().title).toBe('Detach \u201cTriage\u201d?');

    await act(async () => asked().run?.());
    expect(rpcMock.detachAgentSkill).toHaveBeenCalledWith({
      workspaceId: 'ws',
      agentId: 'a1',
      skillId: 'sk-kept',
    });
  });
});

describe('with skill sharing switched off', () => {
  beforeEach(() => {
    rpcMock.getSkillSharingSetting.mockResolvedValue({ membersCanShareSkills: false });
  });

  it('greys out Shared on a private skill, and says why', async () => {
    rpcMock.getSkill.mockResolvedValue(skill({ readVisibility: 'private' }));
    await mount(page('sk-1'));
    expect(button('Shared')?.disabled).toBe(true);
    expect(container.textContent).toContain('Your workspace admin has turned off skill sharing.');
  });

  it('shows an admin what it hides, view-only, with Delete for everyone as the one thing to do', async () => {
    workspaceAdmin.value = true;
    rpcMock.listSkills.mockImplementation(async ({ scope }: { scope?: string }) =>
      scope === 'hidden' ? [theirs({ id: 'sk-h', title: 'Triage', hiddenBySharingOff: true })] : []
    );
    await mount(
      <SkillsPanel serverId="srv" workspaceId="ws" skillId={null} createNonce={0} sharing />
    );
    expect(container.textContent).toContain('Hidden while sharing is off');
    expect(container.textContent).toContain('Triage');

    rpcMock.getSkill.mockResolvedValue(theirs({ hiddenBySharingOff: true }));
    await mount(page('sk-2'));
    expect(container.textContent).toContain(
      'Hidden while skill sharing is off. Only workspace admins can see this page.'
    );
    await act(async () => button('More actions')?.click());
    expect(
      Array.from(document.querySelectorAll('[role="menuitem"]')).find(
        (el) => el.textContent?.trim() === 'Delete for everyone…'
      )
    ).toBeDefined();
    expect(button(/Attach to agent/)).toBeUndefined();
    expect(button(/Duplicate to my Library/)).toBeUndefined();
  });
});

describe('Delete for everyone', () => {
  const menuItem = (label: string) =>
    Array.from(document.querySelectorAll<HTMLElement>('[role="menuitem"]')).find(
      (el) => el.textContent?.trim() === label
    );

  it('is offered to an admin on a shared skill, and asks with the counts', async () => {
    workspaceAdmin.value = true;
    rpcMock.getSkill.mockResolvedValue(theirs());
    rpcMock.previewSkillRemoval.mockResolvedValue({
      title: 'Release notes',
      agentsCount: 2,
      peopleCount: 1,
    });
    await mount(page('sk-2'));
    await act(async () => button('More actions')?.click());
    await act(async () => menuItem('Delete for everyone…')?.click());
    expect(asked().title).toBe('Delete "Release notes" for everyone?');
    expect(asked().description).toBe(
      "It will be deleted for its owner and taken off 2 agents belonging to 1 person, including any frozen copies. This can't be undone."
    );
  });

  it('is offered to an admin on their own shared skill only once other people have it', async () => {
    workspaceAdmin.value = true;
    rpcMock.getSkill.mockResolvedValue(skill());
    await mount(page('sk-1'));
    await act(async () => button('More actions')?.click());
    expect(menuItem('Delete skill')).toBeDefined();
    expect(menuItem('Delete for everyone…')).toBeUndefined();
    await act(async () => root.unmount());
    root = createRoot(container);

    rpcMock.getSkill.mockResolvedValue(skill({ othersAgentsCount: 2, othersPeopleCount: 1 }));
    await mount(page('sk-1'));
    await act(async () => button('More actions')?.click());
    expect(menuItem('Delete for everyone…')).toBeDefined();
  });

  it('is not offered to a member', async () => {
    rpcMock.getSkill.mockResolvedValue(theirs());
    await mount(page('sk-2'));
    expect(button(/Attach to agent/)).toBeDefined();
    expect(button('More actions')).toBeUndefined();
  });
});

describe('deleting a skill', () => {
  it('asks in a dialog, on a server without sharing too', async () => {
    rpcMock.getSkill.mockResolvedValue(
      skill({ readVisibility: 'private', attachedAgentsCount: 1 })
    );
    rpcMock.deleteSkill.mockResolvedValue(undefined);
    await mount(<SkillsPanel serverId="srv" workspaceId="ws" skillId="sk-1" createNonce={0} />);

    await act(async () => button('More actions')?.click());
    const del = Array.from(document.querySelectorAll<HTMLElement>('[role="menuitem"]')).find(
      (el) => el.textContent?.trim() === 'Delete skill'
    );
    await act(async () => del?.click());
    expect(rpcMock.deleteSkill).not.toHaveBeenCalled();
    expect(showModal.mock.lastCall?.[0]).toBe('confirmActionModal');
    expect(asked().title).toBe('Delete "Release notes"?');
    expect(asked().description).toBe('It will be detached from 1 agent. This cannot be undone.');

    await act(async () => asked().run?.());
    expect(rpcMock.deleteSkill).toHaveBeenCalledWith({ workspaceId: 'ws', skillId: 'sk-1' });
  });
});

describe('a copy you keep of a skill someone stopped sharing', () => {
  it('is in your Library, marked, with no menu, and its page offers Detach on each agent', async () => {
    rpcMock.listSkills.mockResolvedValue([keptCopy()]);
    await mount(
      <SkillsPanel serverId="srv" workspaceId="ws" skillId={null} createNonce={0} sharing />
    );
    expect(rpcMock.listSkills).toHaveBeenCalledWith({
      workspaceId: 'ws',
      scope: 'all',
      includeKept: true,
    });
    const card = container.querySelector('[data-skill-card="sk-kept"]') as HTMLElement;
    expect(card.textContent).toContain('No longer updated');
    expect(card.textContent).toContain('From Ada Lovelace · version from 10 Dec');
    expect(card.textContent).toContain('In 1 of your agents');
    expect(card.querySelector('[aria-label="Triage actions"]')).toBeNull();

    rpcMock.getSkill.mockResolvedValue(
      keptCopy({
        attachedAgents: [
          { id: 'a1', name: 'scout', displayName: null, controllerSupportsSkills: true },
        ],
      })
    );
    rpcMock.detachAgentSkill.mockResolvedValue(undefined);
    await act(async () => root.unmount());
    root = createRoot(container);
    await mount(page('sk-kept'));
    expect(button(/Attach to agent/)).toBeUndefined();
    expect(button(/Duplicate to my Library/)).toBeDefined();
    await act(async () => button('Remove from scout')?.click());
    expect(asked().title).toBe('Detach \u201cTriage\u201d?');
    await act(async () => asked().run?.());
    expect(rpcMock.detachAgentSkill).toHaveBeenCalledWith({
      workspaceId: 'ws',
      agentId: 'a1',
      skillId: 'sk-kept',
    });
  });

  it("doesn't tell an agent holding one that there are no skills", async () => {
    rpcMock.listAgentSkills.mockResolvedValue([keptCopy()]);
    rpcMock.listSkills.mockResolvedValue([]);
    await mount(
      <AgentSkillsTab serverId="srv" workspaceId="ws" agentId="a1" agentName="Scout" sharing />
    );
    expect(container.textContent).toContain('No other skills to attach right now.');
    expect(container.textContent).not.toContain('No skills to attach yet.');
  });
});

describe('review fixes', () => {
  it("says a notice couldn't be dismissed", async () => {
    rpcMock.listSkillRemovalNotices.mockResolvedValue([
      {
        id: 'n1',
        skillId: 'sk-9',
        skillTitle: 'Postmortem',
        skillSlug: 'postmortem',
        wasOwner: false,
        agents: [],
        removedAt: '2026-12-14T10:00:00Z',
      },
    ]);
    rpcMock.dismissSkillRemovalNotice.mockRejectedValue(new Error('Server error'));
    await mount(
      <SkillsPanel serverId="srv" workspaceId="ws" skillId={null} createNonce={0} sharing />
    );
    await act(async () => button('Dismiss')?.click());
    await act(async () => {});
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Couldn't dismiss the notice." })
    );
  });

  it("keeps a workspace admin's menu clear of a long title on someone else's card", async () => {
    workspaceAdmin.value = true;
    rpcMock.listSkills.mockResolvedValue([theirs()]);
    await mount(
      <SkillsPanel serverId="srv" workspaceId="ws" skillId={null} createNonce={0} sharing />
    );
    const card = container.querySelector('[data-skill-card="sk-ada"]') as HTMLElement;
    expect(card.querySelector('[aria-label="Release notes actions"]')).not.toBeNull();
    expect(card.querySelector('h3')?.parentElement?.className).toContain('pr-8');
  });

  it("shows no editing errors on a page that's only to read", async () => {
    rpcMock.getSkill.mockResolvedValue(theirs({ description: 'x'.repeat(1100) }));
    await mount(page('sk-ada'));
    expect(container.textContent).not.toContain('Description must be at most');
  });
});

describe("when the sharing state can't be read", () => {
  it('says so, rather than taking it for sharing on and no notices', async () => {
    rpcMock.getSkillSharingSetting.mockRejectedValue(new Error('Server error'));
    rpcMock.listSkillRemovalNotices.mockRejectedValue(new Error('Server error'));
    await mount(
      <SkillsPanel serverId="srv" workspaceId="ws" skillId={null} createNonce={0} sharing />
    );
    expect(container.textContent).toContain('Server error');
    expect(button('Try again')).toBeDefined();
  });
});

describe('attaching your own skill from the skill page', () => {
  it('offers Attach to agent, allows an old-controller agent with warning, and attaches it', async () => {
    const own = skill({ id: 'sk-own', slug: 'release-notes', title: 'Release Notes' });
    rpcMock.getSkill.mockResolvedValue(own);
    await mount(page('sk-own'));

    expect(container.textContent).toContain('None of your agents have this skill yet.');
    expect(container.textContent).toContain(
      'This is the only text an agent reads to decide whether to use this skill, so say when it should be used.'
    );
    expect(container.textContent).not.toContain("Open an agent's Skills section");
    await act(async () => button(/Attach to agent/)?.click());
    expect(showModal.mock.lastCall?.[0]).toBe('attachSkillModal');

    managedAgents.list = [
      {
        agentId: 'a-old',
        name: 'ops-helper',
        displayName: 'Ops helper',
        workspaceId: 'ws',
        canEdit: true,
        controllerSupportsSkills: false,
        machine: { id: 'm1', name: 'Studio Mac', kind: 'console', state: 'online' },
      },
    ];
    rpcMock.listAgentSkills.mockResolvedValue([]);
    rpcMock.attachAgentSkill.mockResolvedValue(undefined);
    const onSuccess = vi.fn();
    const onClose = vi.fn();
    await act(async () => root.unmount());
    root = createRoot(container);
    await mount(
      <Dialog open>
        <AttachSkillModal
          serverId="srv"
          workspaceId="ws"
          skill={own}
          onSuccess={onSuccess}
          onClose={onClose}
        />
      </Dialog>
    );

    expect(container.textContent).toContain(
      'Agents you pick get this skill, and every change you save after that.'
    );
    // No old-controller notice until the old-controller agent is picked.
    expect(container.querySelector('[role="status"]')).toBeNull();

    const input = container.querySelector<HTMLInputElement>('[role="combobox"]');
    expect(input).not.toBeNull();
    await setInputValue(input!, 'ops');
    expect(document.querySelector('[role="listbox"]')?.textContent).toContain(
      'Needs an update before it can use skills · you can still attach'
    );
    const option = document.querySelector<HTMLElement>('[role="option"]');
    expect(option).not.toBeNull();
    await act(async () => option?.click());
    expect(container.querySelector('[role="status"]')?.textContent).toContain(
      "Ops helper won't use it until Switch Console on Studio Mac is updated. It'll still be attached now."
    );
    await act(async () => button('Attach to 1 agent')?.click());

    expect(rpcMock.attachAgentSkill).toHaveBeenCalledWith({
      workspaceId: 'ws',
      agentId: 'a-old',
      skillId: 'sk-own',
    });
    expect(toastMock).toHaveBeenCalledWith({
      title: 'Attached to Ops helper.',
      description: 'Ops helper gets it once Switch Console on Studio Mac is updated.',
    });
    expect(onSuccess).toHaveBeenCalledWith('attached');

    await act(async () => root.unmount());
    root = createRoot(container);
    await mount(
      <Dialog open>
        <AttachSkillModal
          serverId="srv"
          workspaceId="ws"
          skill={{ ...own, hasScripts: true }}
          onSuccess={onSuccess}
          onClose={onClose}
        />
      </Dialog>
    );
    expect(container.textContent).toContain(
      'Includes scripts. Agents you pick get this skill, and every change you save after that.'
    );
  });
});

describe('sticky save bar on own skill', () => {
  it('hides the bar when edits are typed back to baseline, and discards title + companion file edits without prompting on leave', async () => {
    rpcMock.getSkill.mockResolvedValue(
      skill({
        files: { 'notes.md': 'Original note' },
      })
    );
    await mount(page('sk-1'));

    expect(button('Save changes')).toBeUndefined();

    // Typing a change shows the bar; typing it back to the saved baseline hides it again.
    const titleInput = field('Title');
    await setInputValue(titleInput, 'Release notes (edited)');
    expect(button('Save changes')).toBeDefined();
    await setInputValue(titleInput, 'Release notes');
    expect(button('Save changes')).toBeUndefined();

    // Edit both title and a companion file, then click Discard.
    await setInputValue(titleInput, 'Temporary title');
    await act(async () => button(/notes\.md/)?.click());
    const fileTextarea = container.querySelector<HTMLTextAreaElement>(
      'textarea[placeholder="Write the file here…"]'
    );
    expect(fileTextarea).not.toBeNull();
    await setInputValue(fileTextarea!, 'Modified note');
    expect(button('Save changes')).toBeDefined();

    await act(async () => button('Discard')?.click());
    // Discard asks for confirmation first; Stay keeps edits.
    expect(asked().title).toBe('Discard unsaved changes?');
    expect(field('Title').value).toBe('Temporary title');
    await act(async () =>
      (showModal.mock.lastCall?.[1] as { onSuccess?: () => void } | undefined)?.onSuccess?.()
    );
    expect(field('Title').value).toBe('Release notes');
    expect(button('Save changes')).toBeUndefined();
    // Re-open the companion file to verify its content was restored too.
    await act(async () => button(/notes\.md/)?.click());
    expect(
      container.querySelector<HTMLTextAreaElement>('textarea[placeholder="Write the file here…"]')
        ?.value
    ).toBe('Original note');

    // Leaving the page via "Skills" does not prompt for unsaved changes.
    showModal.mockClear();
    await act(async () => button('Skills')?.click());
    expect(showModal).not.toHaveBeenCalled();
  });

  it('clears the save bar and shows All changes saved after saving an empty title or trailing spaces', async () => {
    const initial = skill({ readVisibility: 'private' });
    rpcMock.getSkill.mockResolvedValue(initial);
    rpcMock.updateSkill.mockImplementation(async ({ changes }) => ({
      ...initial,
      title: changes.title ?? initial.title,
      slug: changes.slug ?? initial.slug,
      description: changes.description ?? initial.description,
    }));
    await mount(page('sk-1'));

    // Case 1: saving with an empty title falls back to slug and clears the dirty bar.
    await setInputValue(field('Title'), '');
    expect(button('Save changes')).toBeDefined();
    await act(async () => button('Save changes')?.click());
    await act(async () => {});
    expect(field('Title').value).toBe('release-notes');
    expect(button('Save changes')).toBeUndefined();
    expect(container.textContent).toContain('All changes saved');

    // Case 2: saving with trailing spaces in title/description trims them and clears the dirty bar.
    await setInputValue(field('Title'), 'Release notes   ');
    await setInputValue(field('Description'), 'Write release notes.   ');
    expect(button('Save changes')).toBeDefined();
    await act(async () => button('Save changes')?.click());
    await act(async () => {});
    expect(field('Title').value).toBe('Release notes');
    expect(field('Description').value).toBe('Write release notes.');
    expect(button('Save changes')).toBeUndefined();
    expect(container.textContent).toContain('All changes saved');

    showModal.mockClear();
    await act(async () => button('Skills')?.click());
    expect(showModal).not.toHaveBeenCalled();
  });

  it('disables Title, Short name, and description while a save is in flight', async () => {
    const initial = skill({ readVisibility: 'private' });
    rpcMock.getSkill.mockResolvedValue(initial);
    let resolveSave!: () => void;
    rpcMock.updateSkill.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSave = () => resolve({ ...initial, title: 'Updated' });
        })
    );
    await mount(page('sk-1'));

    await setInputValue(field('Title'), 'Updated');
    await act(async () => {
      button('Save changes')?.click();
    });

    expect(field('Title').disabled).toBe(true);
    expect(field('Short name').disabled).toBe(true);
    expect(field('Description').disabled).toBe(true);

    await act(async () => {
      resolveSave();
    });
    await act(async () => {});

    expect(field('Title').disabled).toBe(false);
    expect(field('Short name').disabled).toBe(false);
    expect(field('Description').disabled).toBe(false);
  });

  it('shows not-found at once after a single getSkill call with the real TitlebarSlot mounted', async () => {
    rpcMock.getSkill.mockRejectedValue(
      new RpcError({
        __switchConsoleRpcError: true,
        code: 'GatewayError',
        message: 'Skill not found',
        data: { status: 404, detail: 'Skill not found' },
      })
    );
    navBox.current = observable({
      params: { serverId: 'srv', kind: 'skills', skillId: 'sk-gone' } as Record<string, unknown>,
    });
    const TitlebarSlot = libraryView.TitlebarSlot!;
    const LibraryPanel = libraryView.MainPanel;
    const qc = new QueryClient();
    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <TitlebarSlot />
          <LibraryPanel />
        </QueryClientProvider>
      );
    });
    await act(async () => {});
    expect(rpcMock.getSkill).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain(
      "This skill isn't available. Its owner may have stopped sharing it."
    );
  });

  it('preserves skills list search text across opening a skill and clicking ‹ Skills', async () => {
    const repoHealth = skill({ id: 'sk-repo', slug: 'repo-health', title: 'Repo Health' });
    const releaseNotes = skill({ id: 'sk-rel', slug: 'release-notes', title: 'Release notes' });
    rpcMock.listSkills.mockResolvedValue([repoHealth, releaseNotes]);
    rpcMock.getSkill.mockResolvedValue(repoHealth);
    navBox.current = observable({
      params: { serverId: 'srv', kind: 'skills' } as Record<string, unknown>,
    });
    const LibraryPanel = libraryView.MainPanel;
    await mount(<LibraryPanel />);

    const search = container.querySelector<HTMLInputElement>(
      'input[placeholder="Search skills…"]'
    )!;
    await setInputValue(search, 'repo');
    expect(search.value).toBe('repo');
    expect(container.textContent).toContain('Repo Health');
    expect(container.textContent).not.toContain('Release notes');

    // Open the skill via its real card button, then return via the real ‹ Skills back button.
    const repoCard = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Open Repo Health"]'
    );
    expect(repoCard).not.toBeNull();
    await act(async () => repoCard!.click());
    await act(async () => {});
    expect(navBox.current.params.skillId).toBe('sk-repo');

    const backButton = button('Skills');
    expect(backButton).toBeDefined();
    await act(async () => backButton!.click());
    await act(async () => {});
    expect(navBox.current.params.skillId).toBeUndefined();

    expect(
      container.querySelector<HTMLInputElement>('input[placeholder="Search skills…"]')?.value
    ).toBe('repo');
    expect(container.textContent).toContain('Repo Health');
    expect(container.textContent).not.toContain('Release notes');
  });

  it('clears the remove-agent error after a successful sharing change or attach', async () => {
    const owned = skill({
      readVisibility: 'public',
      attachedAgentsCount: 1,
      attachedAgents: [{ id: 'a1', name: 'scout', displayName: 'Scout' }],
    });
    rpcMock.getSkill.mockResolvedValue(owned);
    rpcMock.detachAgentSkill.mockRejectedValue(new Error('boom'));
    rpcMock.unshareSkill.mockResolvedValue({ ...owned, readVisibility: 'private' });
    await mount(page('sk-1'));

    // Trigger a detach failure so the panel shows the remove-agent error.
    await act(async () => {
      container.querySelector<HTMLButtonElement>('button[aria-label="Remove from Scout"]')?.click();
    });
    const firstConfirm = showModal.mock.calls.find(([id]) => id === 'confirmActionModal');
    expect(firstConfirm).toBeDefined();
    await act(async () => {
      await (firstConfirm![1] as ConfirmActionDialogArgs).run?.();
    });
    await act(async () => {});
    expect(container.textContent).toContain('boom');

    // A successful sharing change clears the stale remove-agent error.
    await act(async () => button('Private')?.click());
    await act(async () => {});
    expect(container.textContent).not.toContain('boom');

    // Trigger the detach failure again, then verify a successful attach clears it too.
    showModal.mockClear();
    await act(async () => {
      container.querySelector<HTMLButtonElement>('button[aria-label="Remove from Scout"]')?.click();
    });
    const secondConfirm = showModal.mock.calls.find(([id]) => id === 'confirmActionModal');
    expect(secondConfirm).toBeDefined();
    await act(async () => {
      await (secondConfirm![1] as ConfirmActionDialogArgs).run?.();
    });
    await act(async () => {});
    expect(container.textContent).toContain('boom');

    await act(async () => button('Attach')?.click());
    const attachCall = showModal.mock.calls.find(([id]) => id === 'attachSkillModal');
    expect(attachCall).toBeDefined();
    const { onSuccess } = attachCall![1] as { onSuccess: (result: 'ok' | 'gone') => void };
    await act(async () => {
      onSuccess('ok');
    });
    await act(async () => {});
    expect(container.textContent).not.toContain('boom');
  });

  it('asks before removing an agent via × on own and shared skills, and only detaches on confirm', async () => {
    const owned = skill({
      attachedAgentsCount: 1,
      attachedAgents: [{ id: 'a1', name: 'scout', displayName: 'Scout' }],
    });
    rpcMock.getSkill.mockResolvedValue(owned);
    rpcMock.detachAgentSkill.mockResolvedValue(undefined);
    await mount(page('sk-1'));

    await act(async () => {
      container.querySelector<HTMLButtonElement>('button[aria-label="Remove from Scout"]')?.click();
    });
    expect(rpcMock.detachAgentSkill).not.toHaveBeenCalled();
    const ask = asked();
    expect(ask.title).toBe('Remove \u201cRelease notes\u201d from Scout?');
    expect(ask.description).toBe('Scout stops getting this skill from its next message.');
    expect(ask.confirmLabel).toBe('Remove');
    await act(async () => {
      await ask.run?.();
    });
    expect(rpcMock.detachAgentSkill).toHaveBeenCalledWith({
      workspaceId: 'ws',
      agentId: 'a1',
      skillId: 'sk-1',
    });
  });

  it('sizes the inline list to its rows up to max-h-60 (shorter for 3 agents and all-picked, capped and scrollable for 25) and closes on Escape', async () => {
    const owned = skill({ id: 'sk-1', title: 'Release notes' });
    const makeAgents = (count: number) =>
      Array.from({ length: count }, (_, i) => ({
        agentId: `a${i + 1}`,
        name: `agent-${i + 1}`,
        displayName: i === 0 ? 'Scout' : `Helper ${String(i + 1).padStart(2, '0')}`,
        workspaceId: 'ws',
        canEdit: true,
        controllerSupportsSkills: true,
        machine: {
          id: 'm1',
          name: 'build-box',
          kind: 'controller' as const,
          state: 'online' as const,
        },
      }));
    rpcMock.listAgentSkills.mockResolvedValue([]);

    const style = document.createElement('style');
    style.textContent =
      '.max-h-60 { max-height: 240px; } .h-60 { height: 240px; } .overflow-y-auto { overflow-y: auto; }';
    document.head.appendChild(style);
    try {
      // 1. With 3 agents: shown on open, shorter than 240px, and shrinks to one short line when all are picked.
      managedAgents.list = makeAgents(3);
      const onOpenChange = vi.fn();
      await mount(
        <Dialog open onOpenChange={onOpenChange}>
          <DialogContent>
            <AttachSkillModal
              serverId="srv"
              workspaceId="ws"
              skill={owned}
              onClose={() => onOpenChange(false)}
              onSuccess={() => {}}
            />
          </DialogContent>
        </Dialog>
      );
      const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
      const listbox = dialog.querySelector<HTMLElement>('[role="listbox"]')!;
      expect(listbox).not.toBeNull();
      expect(listbox.classList.contains('max-h-60')).toBe(true);
      expect(listbox.classList.contains('h-60')).toBe(false);
      expect(listbox.style.height).toBe('');

      const heightWith3 = Math.round(listbox.getBoundingClientRect().height);
      expect(heightWith3).toBeGreaterThan(0);
      expect(heightWith3).toBeLessThan(240);

      // Pick all 3 agents -> "All your agents are picked." sits as one short line well under 240px.
      for (const label of ['Scout', 'Helper 02', 'Helper 03']) {
        const opt = Array.from(listbox.querySelectorAll<HTMLElement>('[role="option"]')).find(
          (el) => el.textContent?.includes(label)
        )!;
        await act(async () => opt.click());
      }
      expect(listbox.textContent).toBe('All your agents are picked.');
      const heightAllPicked = Math.round(listbox.getBoundingClientRect().height);
      expect(heightAllPicked).toBeGreaterThan(0);
      expect(heightAllPicked).toBeLessThan(heightWith3);
      expect(heightAllPicked).toBeLessThan(80);

      // Escape closes the dialog on the first press without collapsing the list.
      await userEvent.keyboard('{Escape}');
      expect(onOpenChange).toHaveBeenCalledWith(false, expect.anything());
      expect(dialog.querySelector('[role="listbox"]')).not.toBeNull();

      // 2. With 25 agents: capped at 240px and scrolls internally.
      managedAgents.list = makeAgents(25);
      await mount(
        <Dialog open onOpenChange={() => {}}>
          <DialogContent>
            <AttachSkillModal
              serverId="srv"
              workspaceId="ws"
              skill={owned}
              onClose={() => {}}
              onSuccess={() => {}}
            />
          </DialogContent>
        </Dialog>
      );
      const listbox25 = document.querySelector<HTMLElement>('[role="dialog"] [role="listbox"]')!;
      expect(Math.round(listbox25.getBoundingClientRect().height)).toBe(240);
      expect(listbox25.scrollHeight).toBeGreaterThan(listbox25.clientHeight);
    } finally {
      style.remove();
    }
  });

  it('marks the skill dirty when an unnamed companion file is added', async () => {
    const owned = skill({
      id: 'sk-unnamed',
      slug: 'release-notes',
      title: 'Release notes',
      description: 'Writes release notes.',
      content: '---\nname: release-notes\ndescription: Writes release notes.\n---\nBody',
      files: {},
      fileCount: 1,
      canEdit: true,
      readVisibility: 'private',
    });
    rpcMock.getSkill.mockResolvedValue(owned);
    rpcMock.listSkills.mockResolvedValue([owned]);

    await mount(
      <SkillsPanel
        serverId="srv"
        workspaceId="ws"
        skillId="sk-unnamed"
        createNonce={0}
        importNonce={0}
        resetNonce={0}
        supportsImport={true}
        sharing={true}
        mineOnly={false}
        onMineOnlyChange={() => {}}
        query=""
        onQueryChange={() => {}}
      />
    );
    expect(container.querySelector('[role="status"]')).toBeNull();

    const newFileBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('New file')
    )!;
    await act(async () => newFileBtn.click());

    const bar = container.querySelector('[role="status"]');
    expect(bar).not.toBeNull();
    expect(bar?.textContent).toContain('Discard');
    expect(bar?.textContent).toContain('Fix the file errors above before saving.');
  });

  it('shows the no-workspace empty state on a skill detail route when workspaceId is null', async () => {
    activeWorkspaceId.value = null;
    navBox.current = observable({
      params: { serverId: 'srv', kind: 'skills', skillId: 'sk-1' } as Record<string, unknown>,
    });

    await mount(<libraryView.MainPanel />);
    expect(container.textContent).toContain(
      'This server has no workspace yet, so its resources cannot be read.'
    );
  });
});
