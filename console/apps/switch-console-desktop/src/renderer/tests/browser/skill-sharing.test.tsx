/**
 * Skills that are shared with the workspace: the owner's page locks the short
 * name and asks before the skill's reach changes, someone else's skill is only
 * read, and an agent's Skills section treats a kept copy as the one thing that
 * can't be attached again.
 */
import { DEFAULT_SKILL_LIMITS } from '@switch-console/chat-ui/model/skill-files';
import { Dialog } from '@switch-console/chat-ui/primitives/dialog';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
  listSkills: vi.fn(),
  listAgentSkills: vi.fn(),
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
const showModal = vi.hoisted(() => vi.fn());
const navigate = vi.hoisted(() => vi.fn());
const toastMock = vi.hoisted(() => vi.fn());

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { workspaces: rpcMock },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  passesTenantAdminInScope: () => workspaceAdmin.value,
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate }),
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: (id: string) => (args: unknown) => showModal(id, args),
}));
vi.mock('@renderer/lib/modal/use-close-guard', () => ({ useCloseGuard: () => {} }));
vi.mock('@renderer/lib/hooks/use-toast', () => ({ toast: toastMock }));
const managedAgents = vi.hoisted(() => ({ list: [] as unknown[] }));
vi.mock('@renderer/features/managed-agents/use-managed-agents', () => ({
  useManagedAgents: () => ({ data: managedAgents.list, isPending: false, isError: false }),
}));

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
  rpcMock.getSkillLimits.mockResolvedValue(DEFAULT_SKILL_LIMITS);
  rpcMock.listSkills.mockResolvedValue([]);
  rpcMock.getSkillSharingSetting.mockResolvedValue({ membersCanShareSkills: true });
  rpcMock.listSkillRemovalNotices.mockResolvedValue([]);
  workspaceAdmin.value = false;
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
    expect(container.textContent).toContain('Updates reach these agents automatically.');

    const input = container.querySelector<HTMLInputElement>('[role="combobox"]');
    expect(input).not.toBeNull();
    await act(async () => input?.focus());
    for (const name of ['Scout', 'Triage']) {
      const opt = Array.from(container.querySelectorAll<HTMLElement>('[role="option"]')).find(
        (el) => el.textContent?.includes(name)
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
    expect(asked().title).toBe('Detach "Triage"?');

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
    expect(button('Delete for everyone…')).toBeDefined();
    expect(button(/Attach to agent/)).toBeUndefined();
    expect(button(/Duplicate to my Library/)).toBeUndefined();
  });
});

describe('Delete for everyone', () => {
  it('is offered to an admin on a shared skill, and asks with the counts', async () => {
    workspaceAdmin.value = true;
    rpcMock.getSkill.mockResolvedValue(theirs());
    rpcMock.previewSkillRemoval.mockResolvedValue({
      title: 'Release notes',
      agentsCount: 2,
      peopleCount: 1,
    });
    await mount(page('sk-2'));
    await act(async () => button('Delete for everyone…')?.click());
    expect(asked().title).toBe('Delete "Release notes" for everyone?');
    expect(asked().description).toBe(
      "It will be deleted for its owner and taken off 2 agents belonging to 1 person, including any frozen copies. This can't be undone."
    );
  });

  it('is offered to an admin on their own shared skill only once other people have it', async () => {
    workspaceAdmin.value = true;
    rpcMock.getSkill.mockResolvedValue(skill());
    await mount(page('sk-1'));
    expect(button(/Delete skill/)).toBeDefined();
    expect(button('Delete for everyone…')).toBeUndefined();
    await act(async () => root.unmount());
    root = createRoot(container);

    rpcMock.getSkill.mockResolvedValue(skill({ othersAgentsCount: 2, othersPeopleCount: 1 }));
    await mount(page('sk-1'));
    expect(button('Delete for everyone…')).toBeDefined();
  });

  it('is not offered to a member', async () => {
    rpcMock.getSkill.mockResolvedValue(theirs());
    await mount(page('sk-2'));
    expect(button(/Attach to agent/)).toBeDefined();
    expect(button('Delete for everyone…')).toBeUndefined();
  });
});

describe('deleting a skill', () => {
  it('asks in a dialog, on a server without sharing too', async () => {
    rpcMock.getSkill.mockResolvedValue(
      skill({ readVisibility: 'private', attachedAgentsCount: 1 })
    );
    rpcMock.deleteSkill.mockResolvedValue(undefined);
    await mount(<SkillsPanel serverId="srv" workspaceId="ws" skillId="sk-1" createNonce={0} />);

    await act(async () => button(/Delete skill/)?.click());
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
    await act(async () => button('Detach from scout')?.click());
    expect(asked().title).toBe('Detach "Triage"?');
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

    expect(container.textContent).toContain('None of your agents yet.');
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
      'Yours. Changes you save reach these agents automatically.'
    );
    // No old-controller notice until the old-controller agent is picked.
    expect(container.querySelector('[role="status"]')).toBeNull();

    const input = container.querySelector<HTMLInputElement>('[role="combobox"]');
    expect(input).not.toBeNull();
    await act(async () => input?.focus());
    expect(container.textContent).toContain(
      'Needs an update before it can use skills · you can still attach'
    );
    const option = container.querySelector<HTMLElement>('[role="option"]');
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
  });
});

describe('attaching with the + Attach chip', () => {
  it('lists unattached agents, shows blocks/scripts, handles refusal, and toasts on one-tap attach', async () => {
    const shared = theirs({
      id: 'sk-ada-chip',
      slug: 'triage',
      title: 'Triage',
      hasScripts: true,
      attachedAgents: [
        { id: 'a1', name: 'scout', displayName: 'Scout', controllerSupportsSkills: true },
      ],
    });
    managedAgents.list = [
      {
        agentId: 'a1',
        name: 'scout',
        displayName: 'Scout',
        workspaceId: 'ws',
        canEdit: true,
        controllerSupportsSkills: true,
      },
      {
        agentId: 'a2',
        name: 'clash-bot',
        displayName: 'Clash Bot',
        workspaceId: 'ws',
        canEdit: true,
        controllerSupportsSkills: true,
      },
      {
        agentId: 'a3',
        name: 'helper',
        displayName: 'Helper',
        workspaceId: 'ws',
        canEdit: true,
        controllerSupportsSkills: false,
        machine: { id: 'm1', name: 'Studio Mac', kind: 'console', state: 'online' },
      },
    ];
    rpcMock.getSkill.mockResolvedValue(shared);
    rpcMock.listAgentSkills.mockImplementation(({ agentId }: { agentId: string }) => {
      if (agentId === 'a1') return Promise.resolve([shared]);
      if (agentId === 'a2') return Promise.resolve([{ id: 'sk-other', slug: 'triage' }]);
      return Promise.resolve([]);
    });
    rpcMock.attachAgentSkill
      .mockRejectedValueOnce(new Error('Limit reached'))
      .mockResolvedValueOnce(undefined);

    await mount(page('sk-ada-chip'));
    // Opening the page must not fire per-agent skill queries until the chip opens.
    expect(rpcMock.listAgentSkills).not.toHaveBeenCalled();

    const trigger = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Attach to an agent"]'
    );
    expect(trigger).not.toBeNull();
    await act(async () => trigger?.click());

    const popover = document.body.querySelector<HTMLElement>('[data-slot="popover-content"]');
    expect(popover).not.toBeNull();
    expect(popover?.textContent).toContain('By Ada Lovelace');
    expect(popover?.textContent).toContain('includes scripts');
    // Already-attached Scout is omitted from the popover list.
    expect(popover?.textContent).not.toContain('Scout');
    // Clash Bot is disabled with its reason.
    expect(popover?.textContent).toContain('Clash Bot');
    expect(popover?.textContent).toContain('already has a skill called triage');
    // Helper is selectable with the old-controller hint.
    expect(popover?.textContent).toContain('Helper');
    expect(popover?.textContent).toContain('needs an update');

    const helperBtn = [...(popover?.querySelectorAll('button') ?? [])].find((b) =>
      b.textContent?.includes('Helper')
    );
    expect(helperBtn).toBeDefined();
    // First tap fails -> popover stays open and shows refusal in place.
    await act(async () => helperBtn?.click());
    expect(popover?.textContent).toContain('Limit reached');
    // Second tap succeeds -> attaches Helper and emits the toast with the old-controller sentence.
    toastMock.mockClear();
    await act(async () => helperBtn?.click());
    expect(rpcMock.attachAgentSkill).toHaveBeenLastCalledWith({
      workspaceId: 'ws',
      agentId: 'a3',
      skillId: 'sk-ada-chip',
    });
    expect(toastMock).toHaveBeenCalledWith({
      title: 'Attached to Helper.',
      description: 'Helper gets it once Switch Console on Studio Mac is updated.',
    });
  });

  it('still shows the toast when the first attach (0 to 1 agents) remounts the chip before per-agent refetch finishes', async () => {
    const empty = theirs({
      id: 'sk-first',
      slug: 'standup',
      title: 'Standup',
      attachedAgents: [],
    });
    const withOne = theirs({
      id: 'sk-first',
      slug: 'standup',
      title: 'Standup',
      attachedAgents: [
        { id: 'a1', name: 'helper', displayName: 'Helper', controllerSupportsSkills: false },
      ],
    });
    managedAgents.list = [
      {
        agentId: 'a1',
        name: 'helper',
        displayName: 'Helper',
        workspaceId: 'ws',
        canEdit: true,
        controllerSupportsSkills: false,
        machine: { id: 'm1', name: 'Studio Mac', kind: 'console', state: 'online' },
      },
    ];
    let resolveSlowAgentRefetch!: (val: unknown[]) => void;
    let listCalls = 0;
    rpcMock.getSkill.mockResolvedValueOnce(empty).mockResolvedValue(withOne);
    rpcMock.listAgentSkills.mockImplementation(() => {
      listCalls += 1;
      if (listCalls === 1) return Promise.resolve([]);
      // Second call (post-attach invalidation) finishes after getSkill has already remounted the chip.
      return new Promise((resolve) => {
        resolveSlowAgentRefetch = resolve;
      });
    });
    rpcMock.attachAgentSkill.mockResolvedValue(undefined);

    await mount(page('sk-first'));
    const trigger = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Attach to an agent"]'
    );
    await act(async () => trigger?.click());

    const popover = document.body.querySelector<HTMLElement>('[data-slot="popover-content"]');
    const helperBtn = [...(popover?.querySelectorAll('button') ?? [])].find((b) =>
      b.textContent?.includes('Helper')
    );
    toastMock.mockClear();
    await act(async () => helperBtn?.click());
    await act(async () => {
      resolveSlowAgentRefetch?.([withOne]);
    });

    expect(toastMock).toHaveBeenCalledWith({
      title: 'Attached to Helper.',
      description: 'Helper gets it once Switch Console on Studio Mac is updated.',
    });
  });
});
