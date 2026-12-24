import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type {
  OrganizationRole,
  Workspace,
  WorkspaceRole,
} from '@shared/core/workspaces/workspaces';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const state = vi.hoisted(() => ({
  servers: [] as { id: string; name: string }[],
  workspaces: [] as {
    id: string;
    serverId: string;
    name: string;
    tenantId: string | null;
    role: string | null;
  }[],
  activeId: null as string | null,
  setActive: vi.fn(),
  navigate: vi.fn(),
  toast: vi.fn(),
  unavailable: new Set<string>(),
  noMembership: new Set<string>(),
  noCreate: new Set<string>(),
  /** Servers that have organizations, and the ones that refuse adding a workspace. */
  organizations: new Set<string>(),
  noAdd: new Set<string>(),
  /** Servers that give each organization one workspace. */
  oneWorkspace: new Set<string>(),
  /** Servers that keep organizations in the account every Switch product shares. */
  inDirectory: new Set<string>(),
  showModal: vi.fn(),
  listPendingInvitations: vi.fn(),
  acceptPendingInvitation: vi.fn(),
  listJoinableWorkspaces: vi.fn(),
  joinByDomain: vi.fn(),
  requestEmailConfirmation: vi.fn(),
  cloud: 'open' as 'reading' | 'closed' | 'open' | 'failed',
  /** Servers whose own flags say they are Switch Cloud. */
  cloudFlag: new Set<string>(),
  startCloudOnboarding: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    switchServers: {
      listPendingInvitations: state.listPendingInvitations,
      listJoinableWorkspaces: state.listJoinableWorkspaces,
      requestEmailConfirmation: state.requestEmailConfirmation,
      workspaceCreation: (serverId: string) =>
        Promise.resolve({
          canCreate: !state.noCreate.has(serverId),
          canAddWorkspace: !state.noAdd.has(serverId),
          oneWorkspacePerOrganization: state.oneWorkspace.has(serverId),
          organizations: state.organizations.has(serverId),
          organizationsInDirectory: state.inDirectory.has(serverId),
          workspaceId: state.activeId,
        }),
    },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

vi.mock('@renderer/features/switch-servers/switch-cloud-store', () => {
  const availability = () =>
    state.cloud === 'open'
      ? { kind: 'open', url: 'https://cloud.example.invalid' }
      : state.cloud === 'failed'
        ? {
            kind: 'failed',
            headline: 'Could not read the Switch Cloud configuration.',
            detail: 'SWITCH_CLOUD_URL is not a URL: cloud',
          }
        : { kind: state.cloud };
  const origin = () => (state.cloud === 'open' ? 'https://cloud.example.invalid' : null);
  return {
    switchCloudStore: {
      get availability() {
        return availability();
      },
      get origin() {
        return origin();
      },
      load: () => Promise.resolve(availability()),
    },
    isSwitchCloudServer: (server: { url: string }) => new URL(server.url).origin === origin(),
  };
});

vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({
  useFeatureFlags: (serverId: string) => ({ switch_cloud: state.cloudFlag.has(serverId) }),
}));

vi.mock('@renderer/features/onboarding/start-cloud-onboarding', () => ({
  startCloudOnboarding: state.startCloudOnboarding,
}));

vi.mock('@renderer/features/switch-servers/server-availability', () => ({
  serverAvailability: (serverId: string) =>
    state.unavailable.has(serverId) ? 'signed-out' : 'available',
}));

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    init: () => Promise.resolve(),
    recoverStale: () => Promise.resolve(),
    get servers() {
      return state.servers;
    },
    serverById: (id: string) => state.servers.find((s) => s.id === id) ?? null,
    statusFor: () => null,
  },
}));

vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspaceCreationKey: (serverId: string, workspaceId: string | null) => [
    'workspace-creation',
    serverId,
    workspaceId,
  ],
  workspacesStore: {
    get activeId() {
      return state.activeId;
    },
    get active() {
      return state.workspaces.find((w) => w.id === state.activeId) ?? null;
    },
    get workspaces() {
      return state.workspaces;
    },
    serverIdFor: (workspaceId: string) =>
      state.workspaces.find((w) => w.id === workspaceId)?.serverId ?? null,
    onServer: (serverId: string) => state.workspaces.filter((w) => w.serverId === serverId),
    hasNoMembership: (serverId: string) => state.noMembership.has(serverId),
    setActive: state.setActive,
    acceptPendingInvitation: state.acceptPendingInvitation,
    joinByDomain: state.joinByDomain,
  },
}));

vi.mock('@renderer/features/switch-servers/local-server-store', () => ({
  localServerStore: {
    init: () => Promise.resolve(),
    dispose: () => {},
    phase: 'stopped',
    isTransitioning: false,
  },
}));

vi.mock('@renderer/features/switch-servers/remote-server-store', () => ({
  remoteServerStore: {
    init: () => Promise.resolve(),
    dispose: () => {},
    isTransitioning: () => false,
  },
}));

// Presentation of a server — its avatar, icon, status words and drift — is the
// server's business and tested with it. Stubbed so this test is about which
// workspaces the switcher offers and which it refuses.
vi.mock('@renderer/features/switch-servers/server-presentation', () => ({
  ServerDriftIndicator: () => null,
  ServerStatusDot: () => null,
  serverDrift: () => null,
  serverPlacementLabel: () => null,
  serverState: (server: SwitchServer) =>
    state.unavailable.has(server.id) ? 'signed-out' : 'connected',
  serverStatusLabel: (server: SwitchServer) => `${server.name} status`,
}));

vi.mock('@renderer/features/chats/components/chats-offline-note', () => ({
  ChatsOfflineNote: () => null,
}));

vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: state.navigate }),
}));

vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: () => state.showModal,
}));

vi.mock('@renderer/lib/hooks/use-toast', () => ({
  useToast: () => ({ toast: state.toast }),
}));

import { WorkspaceSwitcher } from '@renderer/features/switch-servers/workspace-switcher';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

function server(id: string, name: string): SwitchServer {
  return {
    id,
    name,
    url: `https://${id}.example.invalid/api`,
    dashboardUrl: `https://${id}.example.invalid`,
    managed: false,
    managementKind: null,
    sshHost: null,
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
  };
}

function workspace(
  id: string,
  serverId: string,
  patch: {
    tenantId?: string | null;
    role?: WorkspaceRole | null;
    organization?: { id: string; name: string | null; role: OrganizationRole };
  } = {}
): Workspace {
  const tenantId = patch.tenantId === undefined ? `tenant-${id}` : patch.tenantId;
  return {
    id,
    serverId,
    name: id,
    tenantId,
    slug: tenantId === null ? null : id,
    role: patch.role === undefined ? 'member' : patch.role,
    organizationId: patch.organization?.id ?? null,
    organizationName: patch.organization?.name ?? null,
    organizationRole: patch.organization?.role ?? null,
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
  };
}

/** Mount the switcher on the given servers and workspaces, and open its menu. */
async function openSwitcher(
  servers: SwitchServer[],
  workspaces: Workspace[],
  activeId: string
): Promise<void> {
  state.servers = servers;
  state.workspaces = workspaces;
  state.activeId = activeId;

  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <WorkspaceSwitcher />
      </QueryClientProvider>
    )
  );
  await settle();

  const button = container.querySelector<HTMLElement>('[aria-label="Switch workspace"]');
  expect(button, 'the switcher did not render its trigger').not.toBeNull();
  await act(async () => button!.click());
}

async function settle(): Promise<void> {
  for (let i = 0; i < 8; i++) await act(async () => await Promise.resolve());
}

/** The menu row offering a workspace, by the name shown on it. */
function row(name: string): HTMLElement {
  const found = [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')].find((item) =>
    item.querySelector('[data-row-name]')?.textContent?.startsWith(name)
  );
  expect(found, `no row for ${name}`).toBeDefined();
  return found!;
}

beforeEach(() => {
  state.cloud = 'open';
  state.cloudFlag.clear();
  state.startCloudOnboarding.mockReset().mockResolvedValue(undefined);
  state.setActive.mockReset().mockResolvedValue(undefined);
  state.navigate.mockReset();
  state.toast.mockReset();
  state.unavailable.clear();
  state.noMembership.clear();
  state.noCreate.clear();
  state.organizations.clear();
  state.noAdd.clear();
  state.oneWorkspace.clear();
  state.inDirectory.clear();
  state.showModal.mockReset();
  state.listPendingInvitations.mockReset().mockResolvedValue({ kind: 'listed', invitations: [] });
  state.acceptPendingInvitation.mockReset();
  state.listJoinableWorkspaces.mockReset().mockResolvedValue({ kind: 'listed', workspaces: [] });
  state.joinByDomain.mockReset();
  state.requestEmailConfirmation.mockReset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

describe('the workspaces the switcher offers', () => {
  // A workspace only means anything on its server — two servers can each have a
  // "Default" — so a flat list would offer two rows that read identically.
  it('lists the workspaces on a server under that server', async () => {
    // Without the Switch Cloud heading offered to a build that reaches it.
    state.cloud = 'closed';
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Local dev')],
      [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-1'), workspace('ws-c', 'srv-2')],
      'ws-a'
    );

    const groups = [...document.querySelectorAll<HTMLElement>('[data-slot="dropdown-menu-group"]')];
    const listed = groups.map((group) => [
      group.querySelector('[data-slot="dropdown-menu-label"]')?.textContent,
      // The first span on a row is its name; a second one, where there is one,
      // is the role or the reason it cannot be opened.
      [...group.querySelectorAll('[role="menuitem"] [data-row-name]')].map(
        (name) => name.textContent
      ),
    ]);

    expect(listed[0]?.[0]).toContain('Acme');
    expect(listed[0]?.[1]).toEqual(['ws-a', 'ws-b']);
    expect(listed[1]?.[0]).toContain('Local dev');
    expect(listed[1]?.[1]).toEqual(['ws-c']);
  });

  it('marks the one the window is scoped to', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-1')],
      'ws-b'
    );

    expect(row('ws-a').getAttribute('aria-current')).toBeNull();
    expect(row('ws-b').getAttribute('aria-current')).toBe('true');
  });

  it("names a server's lone built-in workspace after the server", async () => {
    const builtIn = { ...workspace('ws-d', 'srv-1'), name: 'Default', slug: 'default' };
    await openSwitcher([server('srv-1', 'Local Switch server')], [builtIn], 'ws-d');

    const trigger = container!.querySelector<HTMLElement>('[aria-label="Switch workspace"]')!;
    expect(trigger.textContent).toContain('Local Switch server');
    expect(trigger.textContent).not.toContain('Default');
    // The row in the open list is the workspace, so it keeps the workspace's own name.
    expect(row('Default').getAttribute('aria-current')).toBe('true');
    const names = [...document.querySelectorAll('[data-row-name]')].map((el) => el.textContent);
    expect(names).toContain('Default');
    expect(names).not.toContain('Local Switch server');
  });

  it('keeps "Default" on the trigger beside other workspaces on its server', async () => {
    const builtIn = { ...workspace('ws-d', 'srv-1'), name: 'Default', slug: 'default' };
    await openSwitcher(
      [server('srv-1', 'Local Switch server')],
      [builtIn, workspace('ws-a', 'srv-1')],
      'ws-d'
    );

    const trigger = container!.querySelector<HTMLElement>('[aria-label="Switch workspace"]')!;
    expect(trigger.textContent).toContain('Default');
    expect(trigger.textContent).toContain('Local Switch server');
  });

  it('switches to the one clicked', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-1')],
      'ws-a'
    );

    await act(async () => row('ws-b').click());

    expect(state.setActive).toHaveBeenCalledWith('ws-b');
  });
});

/**
 * Two rows the gateway will refuse every call scoped to. A row shown for one
 * has to be unclickable and has to say why, or the app turns a fact it already
 * knows into an error after the click. One this account is no longer a member
 * of is left out of the list (its agents stay on this computer), unless it is
 * still the open workspace, where the row is the only thing that says why.
 */
describe('a workspace that cannot be opened', () => {
  it('leaves out one this account is no longer a member of', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-a', 'srv-1'), workspace('ws-gone', 'srv-1', { role: null })],
      'ws-a'
    );

    const names = [
      ...document.querySelectorAll<HTMLElement>('[role="menuitem"] [data-row-name]'),
    ].map((name) => name.textContent ?? '');
    expect(names.some((name) => name.startsWith('ws-a'))).toBe(true);
    expect(names.some((name) => name.startsWith('ws-gone'))).toBe(false);
  });

  it('refuses the open one this account is no longer a member of', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-a', 'srv-1'), workspace('ws-gone', 'srv-1', { role: null })],
      'ws-gone'
    );

    const gone = row('ws-gone');
    expect(gone.getAttribute('aria-disabled')).toBe('true');
    expect(gone.textContent).toContain('No longer a member');
    expect(gone.title).toContain('no longer a member');
    // Said so it reads right whether an admin removed the account or it left.
    expect(gone.title).toContain('an admin can invite you back');
  });

  /**
   * The row every server is registered with, before the gateway has been asked
   * which workspaces the account has. Once the account turns out to have more
   * than one, nothing can say which this row meant — and a call scoped to it
   * selects no tenant at all, so the gateway answers under whichever workspace
   * the session last selected.
   */
  it('refuses a placeholder the reconcile could not match', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [
        workspace('ws-placeholder', 'srv-1', { tenantId: null, role: null }),
        workspace('ws-a', 'srv-1'),
      ],
      'ws-a'
    );

    const placeholder = row('ws-placeholder');
    expect(placeholder.getAttribute('aria-disabled')).toBe('true');
    expect(placeholder.textContent).toContain('Not matched');
  });

  /**
   * The same state on a server holding one workspace is ordinary rather than
   * broken: there is nothing to confuse it with, and the gateway resolves the
   * account's sole membership to exactly that row. Refusing it would lock the
   * window out of a freshly registered server until a reconcile had run.
   */
  it('still offers a lone workspace that has no tenant yet', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-only', 'srv-1', { tenantId: null, role: null })],
      'ws-only'
    );

    const only = row('ws-only');
    expect(only.getAttribute('aria-disabled')).toBeNull();
    expect(only.textContent).toBe('ws-only');
  });

  it('says what to do instead of sending you back through sign-in', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [
        workspace('ws-placeholder', 'srv-1', { tenantId: null, role: null }),
        workspace('ws-a', 'srv-1'),
      ],
      'ws-a'
    );

    // Signing in re-runs the reconcile, which is what left the row unmatched and
    // would do so again — so the row must not offer it as the way out.
    const reason = row('ws-placeholder').title;
    expect(reason).toContain('Open one of the others');
    expect(reason).not.toMatch(/sign in/i);
  });
});

describe('inviting people from the switcher', () => {
  function inviteButton(workspaceName: string): HTMLButtonElement | undefined {
    const row = [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')].find(
      (item) => item.querySelector('[data-row-name]')?.textContent === workspaceName
    );
    return [...(row?.querySelectorAll('button') ?? [])].find(
      (button) => button.textContent === 'Invite'
    );
  }

  it('is a button on each workspace row the account administers, not only the open one', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [
        workspace('ws-a', 'srv-1', { role: 'admin' }),
        workspace('ws-b', 'srv-1', { role: 'admin' }),
      ],
      'ws-a'
    );

    expect(inviteButton('ws-a')).toBeDefined();
    expect(inviteButton('ws-b')).toBeDefined();
    expect(document.body.textContent).not.toContain('Invite people to');
  });

  it('is greyed out for a member, whom the server would refuse, and opens nothing', async () => {
    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    const invite = inviteButton('ws-a');
    expect(invite?.getAttribute('aria-disabled')).toBe('true');
    await act(async () => invite!.click());
    expect(state.showModal).not.toHaveBeenCalled();
    expect(state.setActive).not.toHaveBeenCalled();
  });

  it('opens the invitation dialog for the row it is on', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-a', 'srv-1', { role: 'admin' })],
      'ws-a'
    );

    await act(async () => inviteButton('ws-a')!.click());
    expect(state.showModal).toHaveBeenCalledWith({ workspaceId: 'ws-a' });
  });

  it('is not offered on a server it is signed out of', async () => {
    state.unavailable.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [workspace('ws-a', 'srv-1', { role: 'admin' })],
      'ws-a'
    );

    expect(inviteButton('ws-a')).toBeUndefined();
  });

  it('is offered only to Org Admins where organizations live in the shared account', async () => {
    // As on the dashboard there: only an Org Admin invites, to the organization.
    state.inDirectory.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Acme')],
      [
        workspace('ws-a', 'srv-1', {
          role: 'admin',
          organization: { id: 'org-a', name: 'A', role: 'member' },
        }),
        workspace('ws-b', 'srv-1', {
          role: 'member',
          organization: { id: 'org-b', name: 'B', role: 'org_admin' },
        }),
      ],
      'ws-a'
    );

    // Each is the only workspace in its organization, so its row goes by the organization's name.
    expect(inviteButton('A')?.getAttribute('aria-disabled')).toBe('true');
    expect(inviteButton('B')?.getAttribute('aria-disabled')).toBeNull();
  });
});

describe('new workspaces from the switcher', () => {
  it('is not offered on a server that says you cannot create one there', async () => {
    // Without the Switch Cloud heading offered to a build that reaches it.
    state.cloud = 'closed';
    state.noCreate.add('srv-2');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Local dev')],
      [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-2')],
      'ws-a'
    );
    await settle();

    const groups = [...document.querySelectorAll<HTMLElement>('[data-slot="dropdown-menu-group"]')];
    const rows = (group: HTMLElement) =>
      [...group.querySelectorAll('[role="menuitem"]')].map((item) => item.textContent);
    expect(rows(groups[0]!)).toContain('New workspace');
    expect(rows(groups[1]!)).not.toContain('New workspace');
  });

  it('ends each server you can use with its own New workspace', async () => {
    // Without the Switch Cloud heading offered to a build that reaches it.
    state.cloud = 'closed';
    state.unavailable.add('srv-3');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Local dev'), server('srv-3', 'Pi')],
      [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-2'), workspace('ws-c', 'srv-3')],
      'ws-a'
    );

    const groups = [...document.querySelectorAll<HTMLElement>('[data-slot="dropdown-menu-group"]')];
    const lastRow = (group: HTMLElement) =>
      [...group.querySelectorAll('[role="menuitem"]')].at(-1)?.textContent;
    expect(groups.map((group) => lastRow(group))).toEqual([
      'New workspace',
      'New workspace',
      undefined,
    ]);
  });
});

describe('organizations in the switcher', () => {
  const ACME = { id: 'o-1', name: 'Acme', role: 'org_admin' } as const;
  const GLOBEX = { id: 'o-2', name: 'Globex', role: 'member' } as const;

  function menuRows(): string[] {
    return [...document.querySelectorAll('[role="menuitem"], [data-org-heading]')].map(
      (item) => item.textContent ?? ''
    );
  }

  it('heads each organization’s workspaces with its name where there are several', async () => {
    state.organizations.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [
        workspace('ws-a', 'srv-1', { organization: ACME, role: 'admin' }),
        workspace('ws-b', 'srv-1', { organization: GLOBEX }),
        workspace('ws-c', 'srv-1', { organization: ACME }),
      ],
      'ws-a'
    );
    await settle();

    const text = menuRows().join(' | ');
    expect(text.indexOf('Acme')).toBeLessThan(text.indexOf('ws-a'));
    expect(text.indexOf('ws-a')).toBeLessThan(text.indexOf('ws-c'));
    expect(text.indexOf('ws-c')).toBeLessThan(text.indexOf('Globex'));
    // Globex has one workspace: one row named after it, with no heading over it.
    expect(text).not.toContain('ws-b');
    expect([...document.querySelectorAll('[data-org-heading]')].map((h) => h.textContent)).toEqual([
      'Acme',
    ]);
  });

  it('lists an organization with one workspace as one row named after it', async () => {
    state.organizations.add('srv-1');
    const inOrganization = (id: string, organization: { id: string; name: string }) => ({
      ...workspace(id, 'srv-1', { organization: { ...organization, role: 'member' } }),
      name: 'Default',
    });
    await openSwitcher(
      [server('srv-1', 'Switch Cloud')],
      [
        inOrganization('ws-a', { id: 'o-1', name: 'sxaq org' }),
        inOrganization('ws-b', { id: 'o-2', name: 'Globex' }),
      ],
      'ws-a'
    );
    await settle();

    expect(document.querySelectorAll('[data-org-heading]')).toHaveLength(0);
    const names = [...document.querySelectorAll('[role="menuitem"] [data-row-name]')].map(
      (el) => el.textContent
    );
    expect(names).toEqual(['sxaq org', 'Globex']);
    expect(row('sxaq org').getAttribute('aria-current')).toBe('true');
    const trigger = container!.querySelector<HTMLElement>('[aria-label="Switch workspace"]')!;
    expect(trigger.textContent).toContain('sxaq org');
    expect(trigger.textContent).toContain('Switch Cloud');
    expect(trigger.textContent).not.toContain('Default');
  });

  it('lists everything unheaded where an organization could not be named', async () => {
    state.organizations.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [
        workspace('ws-a', 'srv-1', { organization: ACME, role: 'admin' }),
        workspace('ws-b', 'srv-1', { organization: { id: 'o-9', name: null, role: 'member' } }),
      ],
      'ws-a'
    );
    await settle();

    expect(document.querySelectorAll('[data-org-heading]')).toHaveLength(0);
    expect(menuRows().some((text) => text.startsWith('Add workspace'))).toBe(false);
  });

  it('offers an org admin Add workspace in their organization only', async () => {
    state.organizations.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [
        workspace('ws-a', 'srv-1', { organization: ACME, role: 'admin' }),
        workspace('ws-b', 'srv-1', { organization: GLOBEX }),
      ],
      'ws-a'
    );
    await settle();

    const adds = menuRows().filter((text) => text.startsWith('Add workspace'));
    expect(adds).toEqual(['Add workspace to Acme']);
    const add = [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')].find(
      (item) => item.textContent === 'Add workspace to Acme'
    )!;
    await act(async () => add.click());

    expect(state.showModal).toHaveBeenCalledWith(
      expect.objectContaining({
        serverId: 'srv-1',
        target: { kind: 'organization-workspace', through: 'ws-a', organizationName: 'Acme' },
      })
    );
  });

  it('names the organization on Add workspace when there is only one', async () => {
    state.organizations.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [workspace('ws-a', 'srv-1', { organization: ACME, role: 'admin' })],
      'ws-a'
    );
    await settle();

    expect(menuRows()).toContain('Add workspace to Acme');
  });

  it('does not offer Add workspace where the server refuses it', async () => {
    state.organizations.add('srv-1');
    state.noAdd.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [workspace('ws-a', 'srv-1', { organization: ACME, role: 'admin' })],
      'ws-a'
    );
    await settle();

    expect(menuRows().some((text) => text.startsWith('Add workspace'))).toBe(false);
  });

  it('offers Add workspace in no organization where each has one workspace', async () => {
    state.organizations.add('srv-1');
    state.oneWorkspace.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [
        workspace('ws-a', 'srv-1', { organization: GLOBEX }),
        workspace('ws-b', 'srv-1', { organization: ACME, role: 'admin' }),
      ],
      'ws-a'
    );
    await settle();

    expect(menuRows().some((text) => text.startsWith('Add workspace'))).toBe(false);
  });

  it('says Create organization where the server has organizations', async () => {
    state.organizations.add('srv-1');
    await openSwitcher(
      [server('srv-1', 'Cloud'), server('srv-2', 'Old')],
      [workspace('ws-a', 'srv-1', { organization: GLOBEX }), workspace('ws-b', 'srv-2')],
      'ws-a'
    );
    await settle();

    const rows = menuRows();
    expect(rows).toContain('Create organization');
    expect(rows).toContain('New workspace');
    const create = [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')].find(
      (item) => item.textContent === 'Create organization'
    )!;
    await act(async () => create.click());
    expect(state.showModal).toHaveBeenCalledWith(
      expect.objectContaining({ serverId: 'srv-1', target: { kind: 'organization' } })
    );
  });
});

describe('invitations to your address in the switcher', () => {
  function invitation(id: string, workspaceName: string) {
    return {
      id,
      tenantId: `tenant-${id}`,
      workspaceName,
      role: 'member',
      expiresAt: '2026-12-01T00:00:00Z',
      invitedBy: 'Ada Lovelace',
    };
  }

  function invitationItems(): HTMLElement[] {
    return [...document.querySelectorAll<HTMLElement>('[data-testid="pending-invitation-item"]')];
  }

  it('counts them on the button and lists them under their server', async () => {
    state.listPendingInvitations.mockResolvedValue({
      kind: 'listed',
      invitations: [invitation('inv-1', 'Skunkworks'), invitation('inv-2', 'Labs')],
    });

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(container!.querySelector('[aria-label="2 invitations waiting"]')).not.toBeNull();
    expect(invitationItems().map((item) => item.textContent)).toEqual([
      'SkunkworksInvited',
      'LabsInvited',
    ]);
    expect(invitationItems()[0]!.title).toBe('Ada Lovelace invited you as member');
  });

  it('shows nothing on a server too old to list them', async () => {
    state.listPendingInvitations.mockResolvedValue({ kind: 'unsupported' });

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(container!.querySelector('[aria-label$="waiting"]')).toBeNull();
    expect(invitationItems()).toHaveLength(0);
    expect(document.body.textContent).not.toContain('invitations to your address');
  });

  it('says so when the server could not be asked', async () => {
    state.listPendingInvitations.mockRejectedValue(new Error('gateway unreachable'));

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(document.body.textContent).toContain('Could not check for invitations to your address.');
  });

  it('says nothing about an unconfirmed address in the switcher', async () => {
    const unconfirmed = {
      kind: 'email_unverified',
      message: 'Confirm your email address first.',
    };
    state.listPendingInvitations.mockResolvedValue(unconfirmed);
    state.listJoinableWorkspaces.mockResolvedValue(unconfirmed);

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(
      container!.querySelector('[aria-label="Confirm your email address to see invitations"]')
    ).toBeNull();
    expect(document.querySelector('[data-testid="confirm-email-notice"]')).toBeNull();
    expect(document.body.textContent).not.toContain('Confirm your email address first.');
  });

  it('does not ask a server you are not signed in to', async () => {
    state.unavailable.add('srv-2');

    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Local dev')],
      [workspace('ws-a', 'srv-1'), workspace('ws-c', 'srv-2')],
      'ws-a'
    );

    expect(state.listPendingInvitations).toHaveBeenCalledWith('srv-1');
    expect(state.listPendingInvitations).not.toHaveBeenCalledWith('srv-2');
  });

  it('accepts one, opens the workspace it joins and asks again', async () => {
    state.listPendingInvitations.mockResolvedValue({
      kind: 'listed',
      invitations: [invitation('inv-1', 'Skunkworks')],
    });
    state.acceptPendingInvitation.mockResolvedValue(workspace('ws-new', 'srv-1'));

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');
    await act(async () => invitationItems()[0]!.click());
    await settle();

    expect(state.acceptPendingInvitation).toHaveBeenCalledWith(
      'srv-1',
      expect.objectContaining({ id: 'inv-1' })
    );
    expect(state.setActive).toHaveBeenCalledWith('ws-new');
    expect(state.navigate).toHaveBeenCalledWith('server', { serverId: 'srv-1' });
    expect(state.listPendingInvitations).toHaveBeenCalledTimes(2);
  });

  it('says why when accepting fails, and asks again', async () => {
    state.listPendingInvitations.mockResolvedValue({
      kind: 'listed',
      invitations: [invitation('inv-1', 'Skunkworks')],
    });
    state.acceptPendingInvitation.mockRejectedValue(new Error('This invitation has been revoked'));

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');
    await act(async () => invitationItems()[0]!.click());
    await settle();

    expect(state.toast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: 'Could not join Skunkworks',
        description: expect.stringContaining('This invitation has been revoked'),
      })
    );
    expect(state.setActive).not.toHaveBeenCalled();
    expect(state.listPendingInvitations).toHaveBeenCalledTimes(2);
  });
});

describe('workspaces open to your e-mail domain', () => {
  function joinableItems(): HTMLElement[] {
    return [...document.querySelectorAll<HTMLElement>('[data-testid="joinable-workspace-item"]')];
  }

  it('lists them under their server without counting them as invitations', async () => {
    state.listJoinableWorkspaces.mockResolvedValue({
      kind: 'listed',
      workspaces: [{ tenantId: 't-9', workspaceName: 'Skunkworks', domain: 'acme.example' }],
    });

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(container!.querySelector('[aria-label$="waiting"]')).toBeNull();
    expect(joinableItems().map((item) => item.textContent)).toEqual(['SkunkworksJoin']);
    expect(joinableItems()[0]!.title).toBe('Open to anyone at acme.example');
  });

  it('joins one, opens it and asks again', async () => {
    state.listJoinableWorkspaces.mockResolvedValue({
      kind: 'listed',
      workspaces: [{ tenantId: 't-9', workspaceName: 'Skunkworks', domain: 'acme.example' }],
    });
    state.joinByDomain.mockResolvedValue(workspace('ws-new', 'srv-1'));

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');
    await act(async () => joinableItems()[0]!.click());
    await settle();

    expect(state.joinByDomain).toHaveBeenCalledWith(
      'srv-1',
      expect.objectContaining({ tenantId: 't-9' })
    );
    expect(state.setActive).toHaveBeenCalledWith('ws-new');
    expect(state.listJoinableWorkspaces).toHaveBeenCalledTimes(2);
  });

  it('says so when the server could not be asked', async () => {
    state.listJoinableWorkspaces.mockRejectedValue(new Error('gateway unreachable'));

    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(document.body.textContent).toContain(
      'Could not check for workspaces open to your e-mail domain.'
    );
  });
});

describe('a build without Switch Cloud', () => {
  it.each(['closed', 'reading'] as const)(
    'lists every workspace under its server all the same (Cloud %s)',
    async (cloud) => {
      state.cloud = cloud;
      await openSwitcher(
        [server('srv-1', 'Acme'), server('srv-2', 'Local dev')],
        [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-1'), workspace('ws-c', 'srv-2')],
        'ws-c'
      );

      const rows = [...document.querySelectorAll('[role="menuitem"] [data-row-name]')].map(
        (el) => el.textContent
      );
      expect(rows).toEqual(expect.arrayContaining(['ws-a', 'ws-b', 'ws-c']));
    }
  );
});

describe('a Switch Cloud setting that cannot be read', () => {
  it('says so under the servers, instead of the Cloud just losing its mark', async () => {
    state.cloud = 'failed';
    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    const alert = document.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('Could not read the Switch Cloud configuration.');
    expect(alert?.textContent).toContain('SWITCH_CLOUD_URL is not a URL: cloud');
  });

  it('says nothing when the Cloud was read', async () => {
    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(document.body.textContent).not.toContain('Switch Cloud configuration');
  });
});

describe('finding a workspace in the menu', () => {
  async function type(text: string): Promise<void> {
    const input = document.querySelector<HTMLInputElement>('input[aria-label="Find a workspace"]');
    expect(input, 'no search box').not.toBeNull();
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    await act(async () => {
      setValue.call(input, text);
      input!.dispatchEvent(new Event('input', { bubbles: true }));
    });
  }

  function names(): (string | null | undefined)[] {
    return [...document.querySelectorAll('[role="menuitem"] [data-row-name]')].map(
      (el) => el.textContent
    );
  }

  it('narrows the list to the workspaces whose name matches', async () => {
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Local dev')],
      [workspace('platform', 'srv-1'), workspace('docs', 'srv-1'), workspace('scratch', 'srv-2')],
      'platform'
    );

    await type('doc');

    expect(names()).toEqual(['docs']);
    expect(document.body.textContent).not.toContain('Local dev');
  });

  it("keeps all of a server's workspaces when the server's name matches", async () => {
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Local dev')],
      [workspace('platform', 'srv-1'), workspace('docs', 'srv-1'), workspace('scratch', 'srv-2')],
      'platform'
    );

    await type('acme');

    expect(names()).toEqual(['platform', 'docs']);
  });

  it('finds a workspace by its organization’s name', async () => {
    await openSwitcher(
      [server('srv-1', 'Cloud')],
      [
        workspace('ws-a', 'srv-1', { organization: { id: 'o-1', name: 'Acme', role: 'member' } }),
        workspace('ws-b', 'srv-1', { organization: { id: 'o-2', name: 'Globex', role: 'member' } }),
      ],
      'ws-a'
    );

    await type('glob');

    expect(names()).toEqual(['Globex']);
  });

  it('says so when nothing matches', async () => {
    await openSwitcher([server('srv-1', 'Acme')], [workspace('platform', 'srv-1')], 'platform');

    await type('zzz');

    expect(names()).toEqual([]);
    expect(document.body.textContent).toContain('No workspace or server matches');
  });
});

describe('the server headings', () => {
  it('names each server and nothing else: no address, no "Official"', async () => {
    await openSwitcher(
      [server('cloud', 'Switch Cloud'), server('srv-2', 'Local dev')],
      [workspace('ws-a', 'cloud'), workspace('ws-b', 'srv-2')],
      'ws-a'
    );

    const labels = [...document.querySelectorAll('[data-slot="dropdown-menu-label"]')].map(
      (el) => el.textContent
    );
    expect(labels[0]).toBe('Switch Cloud');
    expect(labels[1]).toBe('Local dev');
  });
});

describe('a server with no workspace to show yet', () => {
  function menuText(): string[] {
    return [...document.querySelectorAll('[role="menuitem"]')].map((el) => el.textContent ?? '');
  }

  it('collapses a server you are signed out of to one row with Sign in', async () => {
    state.unavailable.add('srv-2');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Globex')],
      [workspace('ws-a', 'srv-1'), { ...workspace('Globex', 'srv-2', { tenantId: null }) }],
      'ws-a'
    );

    expect(document.body.textContent).toContain('Globex status');
    expect(names()).not.toContain('Globex');

    await act(async () => button('Sign in').click());
    expect(state.setActive).toHaveBeenCalledWith('Globex');
    expect(state.navigate).toHaveBeenCalledWith('server', { serverId: 'srv-2' });
  });

  it('says there is no workspace yet when the account belongs to none', async () => {
    state.noMembership.add('cloud');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('cloud', 'Switch Cloud')],
      [workspace('ws-a', 'srv-1'), workspace('Switch Cloud', 'cloud', { tenantId: null })],
      'ws-a'
    );

    expect(document.body.textContent).toContain('No workspace yet');
    expect(menuText()).toContain('New workspace');
    expect(names()).not.toContain('Switch Cloud');
  });

  it('points at an organization admin, not an invitation here, where organizations live in the shared account', async () => {
    state.noMembership.add('cloud');
    state.inDirectory.add('cloud');
    state.noCreate.add('cloud');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('cloud', 'Switch Cloud')],
      [workspace('ws-a', 'srv-1'), workspace('Switch Cloud', 'cloud', { tenantId: null })],
      'ws-a'
    );

    expect(document.body.textContent).toContain(
      'No workspace yet — ask an admin of your organization to invite you.'
    );
    expect(document.body.textContent).not.toContain('accept an invitation below');
  });

  it('names the button after the missing workspace while the placeholder is open', async () => {
    state.noMembership.add('cloud');
    state.servers = [server('cloud', 'Switch Cloud')];
    state.workspaces = [workspace('Switch Cloud', 'cloud', { tenantId: null })];
    state.activeId = 'Switch Cloud';
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    await act(async () =>
      root!.render(
        <QueryClientProvider client={client}>
          <WorkspaceSwitcher />
        </QueryClientProvider>
      )
    );

    const trigger = container.querySelector('[aria-label="Switch workspace"]');
    expect(trigger?.textContent).toContain('No workspace yet');
  });
});

function names(): (string | null | undefined)[] {
  return [...document.querySelectorAll('[role="menuitem"] [data-row-name]')].map(
    (el) => el.textContent
  );
}

function button(label: string): HTMLElement {
  const found = [...document.querySelectorAll<HTMLElement>('button')].find(
    (el) => el.textContent === label
  );
  expect(found, `no ${label} button`).toBeDefined();
  return found!;
}

function hasButton(label: string): boolean {
  return [...document.querySelectorAll('button')].some((el) => el.textContent === label);
}

/** The server heading named `name`, and the group under it. */
function group(name: string): HTMLElement {
  const found = [
    ...document.querySelectorAll<HTMLElement>('[data-slot="dropdown-menu-group"]'),
  ].find((el) => el.querySelector('[data-slot="dropdown-menu-label"]')?.textContent === name);
  expect(found, `no ${name} heading`).toBeDefined();
  return found!;
}

describe('Switch Cloud in the switcher', () => {
  it('is offered, with its cloud and Get started, where this build reaches it and it is not here', async () => {
    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    const cloud = group('Switch Cloud');
    expect(
      cloud.querySelector('[data-slot="dropdown-menu-label"] svg.lucide-cloud')
    ).not.toBeNull();
    expect(cloud.textContent).toContain('Not set up yet');
    expect(hasButton('Sign in')).toBe(false);

    await act(async () => button('Get started').click());
    expect(state.startCloudOnboarding).toHaveBeenCalledTimes(1);
  });

  it('is not offered where this build cannot reach it', async () => {
    state.cloud = 'closed';
    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    expect(document.body.textContent).not.toContain('Switch Cloud');
    expect(hasButton('Get started')).toBe(false);
  });

  it('says so when Get started cannot reach the Cloud', async () => {
    state.startCloudOnboarding.mockRejectedValue(new Error('offline'));
    await openSwitcher([server('srv-1', 'Acme')], [workspace('ws-a', 'srv-1')], 'ws-a');

    await act(async () => button('Get started').click());
    await settle();
    expect(state.toast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: 'Could not connect to Switch Cloud',
        variant: 'destructive',
      })
    );
  });

  it('heads its own entry with its cloud', async () => {
    await openSwitcher(
      [server('cloud', 'Switch Cloud'), server('srv-2', 'Acme')],
      [workspace('ws-a', 'cloud'), workspace('ws-b', 'srv-2')],
      'ws-a'
    );

    const headings = document.querySelectorAll('[data-slot="dropdown-menu-label"]');
    expect(headings).toHaveLength(2);
    expect(group('Switch Cloud').querySelector('svg.lucide-cloud')).not.toBeNull();
    expect(group('Acme').querySelector('svg.lucide-cloud')).toBeNull();
  });

  it('heads with its cloud a server that says it is Switch Cloud at another address', async () => {
    state.cloudFlag.add('srv-2');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('srv-2', 'Staging Cloud')],
      [workspace('ws-a', 'srv-1'), workspace('ws-b', 'srv-2')],
      'ws-a'
    );

    expect(group('Staging Cloud').querySelector('svg.lucide-cloud')).not.toBeNull();
  });

  it('offers Get started, not Sign in, on its entry never onboarded on', async () => {
    state.unavailable.add('cloud');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('cloud', 'Switch Cloud')],
      [workspace('ws-a', 'srv-1'), workspace('Switch Cloud', 'cloud', { tenantId: null })],
      'ws-a'
    );

    expect(group('Switch Cloud').textContent).toContain('Not set up yet');
    expect(hasButton('Sign in')).toBe(false);
    await act(async () => button('Get started').click());
    expect(state.startCloudOnboarding).toHaveBeenCalledTimes(1);
    expect(state.setActive).not.toHaveBeenCalled();
  });

  it('offers Sign in on its entry onboarded on before and signed out of since', async () => {
    state.unavailable.add('cloud');
    await openSwitcher(
      [server('srv-1', 'Acme'), server('cloud', 'Switch Cloud')],
      [workspace('ws-a', 'srv-1'), workspace('Acme Cloud', 'cloud')],
      'ws-a'
    );

    expect(group('Switch Cloud').textContent).toContain('Switch Cloud status');
    expect(hasButton('Get started')).toBe(false);
    await act(async () => button('Sign in').click());
    expect(state.setActive).toHaveBeenCalledWith('Acme Cloud');
    expect(state.startCloudOnboarding).not.toHaveBeenCalled();
  });
});
