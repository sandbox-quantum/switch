/**
 * Choosing a workspace on a server you have just signed in to.
 *
 * The interesting behaviour is not the list — it is what the pages do with the
 * three answers the server can give. None, one and several each lead somewhere
 * different, being asked and failing is not the same as being asked and told
 * "none", and the sections the server cannot answer for at all are absent
 * rather than drawn empty.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const resolveWorkspaces = vi.hoisted(() => vi.fn());
const createWorkspace = vi.hoisted(() => vi.fn());
const setActiveWorkspace = vi.hoisted(() => vi.fn());
const listPendingInvitations = vi.hoisted(() => vi.fn());
const acceptPendingInvitation = vi.hoisted(() => vi.fn());
const listJoinableWorkspaces = vi.hoisted(() => vi.fn());
const joinByDomain = vi.hoisted(() => vi.fn());
const workspaceCreation = vi.hoisted(() => vi.fn());
const onboardingState = vi.hoisted(() => vi.fn());
const listOrganizationsWithoutWorkspace = vi.hoisted(() => vi.fn());
const leaveOrganization = vi.hoisted(() => vi.fn());
const acceptInvitation = vi.hoisted(() => vi.fn());
const oidcLogin = vi.hoisted(() => vi.fn());
const listManagedAgents = vi.hoisted(() => vi.fn());
const navigate = vi.hoisted(() => vi.fn());
/** The rows this install holds on the server, as the workspaces store has them. */
const held = vi.hoisted(() => ({ rows: [] as Array<Record<string, unknown>> }));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
  // The organization page is buddy's frame, which types its lines out before
  // the card; asked for reduced motion before anything renders, it is drawn
  // at rest. Motion reads the setting once per page load.
  const media = window.matchMedia.bind(window);
  window.matchMedia = (query: string) => {
    const list = media(query);
    if (query.includes('prefers-reduced-motion'))
      Object.defineProperty(list, 'matches', { value: true });
    return list;
  };
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    switchServers: {
      resolveWorkspaces,
      listPendingInvitations,
      listJoinableWorkspaces,
      workspaceCreation,
      onboardingState,
      listOrganizationsWithoutWorkspace,
      leaveOrganization,
      switchCloud: () => Promise.resolve(null),
    },
    managedAgents: { list: listManagedAgents },
    embeddedController: { precheckProviders: () => {} },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspaceCreationKey: (serverId: string, workspaceId: string | null) => [
    'workspace-creation',
    serverId,
    workspaceId,
  ],
  workspacesStore: {
    setActive: setActiveWorkspace,
    create: createWorkspace,
    acceptPendingInvitation,
    acceptInvitation,
    joinByDomain,
    idOnServerInScope: () => 'ws-1',
    onServer: () => held.rows,
  },
}));

const SERVER = vi.hoisted(() => ({
  id: 'srv-1',
  name: 'switch.example.com',
  url: 'https://switch.example.com:8000',
  dashboardUrl: 'https://switch.example.com',
}));

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    setActive: vi.fn(),
    errorText: null,
    serverById: (id: string | null) => (id === SERVER.id ? SERVER : null),
    statusFor: () => ({
      serverId: SERVER.id,
      connected: true,
      user: { id: 'user-1', name: 'Ada Lovelace', email: 'ada@example.test', role: 'member' },
    }),
    signInError: () => null,
    // Stepping back off the picker draws the sign-in page, which reads these.
    ensureAuthConfig: () => Promise.resolve(),
    authConfigFor: () => ({
      passwordLoginEnabled: true,
      oidcEnabled: false,
      oidcProviderLabel: null,
      oidcLoginOptions: [],
      oidcBrowserHandoff: false,
      accountDeletionEnabled: false,
      testAccountResetEnabled: false,
    }),
    authConfigCheckFailed: () => false,
    authConfigFailure: () => null,
    authConfigChecking: () => false,
    passwordLogin: () => Promise.resolve(true),
    oidcLogin,
  },
}));

// The page after the workspace, and not what these tests are about — stubbed
// so reaching it is a fact the test can assert without dragging in this
// computer's setup behind it.
vi.mock('@renderer/features/switch-buddy/buddy-step', () => ({
  BuddyStep: () => <div>Meet switch-buddy</div>,
}));

vi.mock('@renderer/features/free-beta/free-beta-landing', () => ({
  readFreeBetaBeforeLanding: () => Promise.resolve(),
}));

vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate }),
}));

vi.mock('@renderer/lib/telemetry/report', () => ({ report: vi.fn() }));

import { runInAction } from 'mobx';
import { OnboardingFlow } from '@renderer/features/onboarding/onboarding-flow';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';

function workspace(id: string, name: string, organization: string | null = null) {
  return {
    id,
    serverId: 'srv-1',
    name,
    tenantId: `tenant-${id}`,
    slug: name.toLowerCase(),
    role: 'member' as const,
    organizationId: organization === null ? null : `org-${organization}`,
    organizationName: organization,
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
  };
}

function invitation(id: string, workspaceName: string) {
  return {
    id,
    tenantId: `tenant-${id}`,
    workspaceName,
    role: 'member' as const,
    expiresAt: '2026-12-01T00:00:00Z',
    invitedBy: 'Ada Lovelace',
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  listManagedAgents.mockReset().mockResolvedValue([]);
  navigate.mockReset();
  resolveWorkspaces.mockReset();
  createWorkspace.mockReset();
  setActiveWorkspace.mockReset().mockResolvedValue(undefined);
  listPendingInvitations.mockReset().mockResolvedValue({ kind: 'listed', invitations: [] });
  acceptPendingInvitation.mockReset();
  listJoinableWorkspaces.mockReset().mockResolvedValue({ kind: 'listed', workspaces: [] });
  joinByDomain.mockReset();
  workspaceCreation.mockReset().mockResolvedValue({
    canCreate: true,
    canAddWorkspace: false,
    oneWorkspacePerOrganization: true,
    organizations: true,
    workspaceId: 'ws-1',
  });
  // A server that asks nothing of its own: these tests are about the
  // workspace pages, `onboarding-server-steps.test.tsx` about what it asks.
  onboardingState.mockReset().mockResolvedValue({ license: null, teamSurvey: null });
  listOrganizationsWithoutWorkspace
    .mockReset()
    .mockResolvedValue({ kind: 'listed', organizations: [] });
  leaveOrganization.mockReset().mockResolvedValue({ warning: null });
  acceptInvitation.mockReset();
  oidcLogin.mockReset().mockResolvedValue(true);
  held.rows = [];
  onboardingStore.reset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
  // A flow left with a server is saved for the next launch, and the next test
  // file in this browser would start as that launch.
  onboardingStore.reset();
});

/** The flow, opened at the page that follows a successful sign-in. */
async function renderAtPickWorkspace(): Promise<HTMLDivElement> {
  onboardingStore.connected(SERVER as never, 'external', false);
  onboardingStore.goTo('pickWorkspace');
  return renderFlow();
}

/** The flow, drawn afresh where the store has it: as on returning from Settings. */
async function renderFlow(): Promise<HTMLDivElement> {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <OnboardingFlow />
      </QueryClientProvider>
    )
  );
  await settle();
  return container;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function settle(): Promise<void> {
  for (let i = 0; i < 20; i++) await act(async () => await Promise.resolve());
}

async function click(el: HTMLElement, text: string): Promise<void> {
  const found = [...el.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
    b.textContent?.includes(text)
  );
  expect(found, `nothing to click named ${text}`).toBeDefined();
  await act(async () => found!.click());
  await settle();
}

async function typeName(el: HTMLElement, value: string): Promise<void> {
  const input = el.querySelector<HTMLInputElement>('#org-name');
  expect(input, 'no name field').not.toBeNull();
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(input, value);
    input!.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

describe('picking a workspace after signing in', () => {
  it('lists the workspaces the account is a member of', async () => {
    resolveWorkspaces.mockResolvedValue([
      workspace('ws-1', 'Acme'),
      workspace('ws-2', 'Skunkworks'),
    ]);

    const el = await renderAtPickWorkspace();

    expect(resolveWorkspaces).toHaveBeenCalledWith('srv-1');
    expect(el.textContent).toContain('Choose your workspace');
    expect(el.textContent).toContain('Acme');
    expect(el.textContent).toContain('Skunkworks');
    expect(el.textContent).toContain('Set up a new organization');
  });

  it('leaves out the invite and join rows on a server too old to list them', async () => {
    // It cannot say whether anyone invited you or which workspaces are open to
    // your domain, so an empty section would be a claim it never made.
    resolveWorkspaces.mockResolvedValue([
      workspace('ws-1', 'Acme'),
      workspace('ws-2', 'Skunkworks'),
    ]);
    listPendingInvitations.mockResolvedValue({ kind: 'unsupported' });
    listJoinableWorkspaces.mockResolvedValue({ kind: 'unsupported' });

    const el = await renderAtPickWorkspace();

    expect(el.textContent).not.toContain('Join');
    expect(el.textContent).not.toContain('Accept');
    expect(el.textContent).not.toContain('invited you');
    expect(el.textContent).not.toContain('domain');
  });

  it('offers invitations to your address beside your memberships', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    listPendingInvitations.mockResolvedValue({
      kind: 'listed',
      invitations: [invitation('inv-1', 'Skunkworks')],
    });

    const el = await renderAtPickWorkspace();

    // One membership is no longer the only way forward, so nothing is chosen.
    expect(setActiveWorkspace).not.toHaveBeenCalled();
    expect(onboardingStore.page).toBe('pickWorkspace');
    const rows = el.querySelectorAll('[data-testid="pending-invitation-row"]');
    expect(rows).toHaveLength(1);
    expect(rows[0]!.textContent).toContain('Skunkworks');
    expect(rows[0]!.textContent).toContain('Ada Lovelace invited you as member');
    expect(rows[0]!.textContent).toContain('Invited');
    expect(el.textContent).toContain('You’re a member of these, or can join them.');
  });

  it('joins the workspace an invitation is for and opens it', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    listPendingInvitations.mockResolvedValue({
      kind: 'listed',
      invitations: [invitation('inv-1', 'Skunkworks')],
    });
    acceptPendingInvitation.mockResolvedValue(workspace('ws-9', 'Skunkworks'));

    const el = await renderAtPickWorkspace();
    // With an invitation waiting, having no memberships is not a reason to
    // skip ahead to creating one.
    expect(onboardingStore.page).toBe('pickWorkspace');
    await click(el, 'Accept');

    expect(acceptPendingInvitation).toHaveBeenCalledWith(
      'srv-1',
      expect.objectContaining({ id: 'inv-1' })
    );
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-9');
    expect(onboardingStore.page).toBe('meetBuddy');
  });

  it('stays on the picker with the error when accepting fails', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    listPendingInvitations.mockResolvedValue({
      kind: 'listed',
      invitations: [invitation('inv-1', 'Skunkworks')],
    });
    acceptPendingInvitation.mockRejectedValue(new Error('This invitation has been revoked'));

    const el = await renderAtPickWorkspace();
    await click(el, 'Accept');

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(el.textContent).toContain('This invitation has been revoked');
    expect(setActiveWorkspace).not.toHaveBeenCalled();
  });

  it('does not choose for you when the invitation check failed', async () => {
    // Skipping ahead on one membership would hide an invitation the page could
    // not rule out.
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    listPendingInvitations.mockRejectedValue(new Error('gateway unreachable'));

    const el = await renderAtPickWorkspace();

    expect(setActiveWorkspace).not.toHaveBeenCalled();
    expect(el.textContent).toContain('gateway unreachable');
    expect([...el.querySelectorAll('button')].map((b) => b.textContent)).toContain('Retry');
  });

  it('does not offer workspaces open to your e-mail domain to someone already in one', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    listJoinableWorkspaces.mockResolvedValue({
      kind: 'listed',
      workspaces: [
        {
          tenantId: 't-9',
          workspaceName: 'Skunkworks',
          organizationName: null,
          domain: 'acme.example',
        },
      ],
    });

    const el = await renderAtPickWorkspace();

    // Nothing to choose between: the one they are in opens.
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(el.querySelectorAll('[data-testid="joinable-workspace-row"]')).toHaveLength(0);
  });

  it('goes on for someone already in a workspace though the domain check failed', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    listJoinableWorkspaces.mockRejectedValue(new Error('gateway unreachable'));

    await renderAtPickWorkspace();

    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
  });

  it('offers workspaces open to your e-mail domain to someone in none who cannot set one up, and joins one', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      workspaceId: 'ws-1',
    });
    listJoinableWorkspaces.mockResolvedValue({
      kind: 'listed',
      workspaces: [
        {
          tenantId: 't-9',
          workspaceName: 'Skunkworks',
          organizationName: null,
          domain: 'acme.example',
        },
      ],
    });
    joinByDomain.mockResolvedValue(workspace('ws-9', 'Skunkworks'));

    const el = await renderAtPickWorkspace();

    expect(setActiveWorkspace).not.toHaveBeenCalled();
    const rows = el.querySelectorAll('[data-testid="joinable-workspace-row"]');
    expect(rows).toHaveLength(1);
    expect(rows[0]!.textContent).toContain('Open to anyone at acme.example');
    await click(el, 'Join');

    expect(joinByDomain).toHaveBeenCalledWith(
      'srv-1',
      expect.objectContaining({ tenantId: 't-9' })
    );
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-9');
    expect(onboardingStore.page).toBe('meetBuddy');
  });

  it('goes on to setting up an organization past a workspace open to your e-mail domain', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    listJoinableWorkspaces.mockResolvedValue({
      kind: 'listed',
      workspaces: [
        {
          tenantId: 't-9',
          workspaceName: 'Default',
          organizationName: null,
          domain: 'acme.example',
        },
      ],
    });

    const el = await renderAtPickWorkspace();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).not.toContain('Open to anyone at acme.example');
    expect(el.textContent).not.toContain('Choose your');
  });

  it('does not choose for you when the domain check failed', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      workspaceId: 'ws-1',
    });
    listJoinableWorkspaces.mockRejectedValue(new Error('gateway unreachable'));

    const el = await renderAtPickWorkspace();

    expect(setActiveWorkspace).not.toHaveBeenCalled();
    expect(el.textContent).toContain('gateway unreachable');
  });

  it('draws a spinner and nothing of the first run while it asks where the account stands', async () => {
    resolveWorkspaces.mockReturnValue(new Promise(() => {}));

    const el = await renderAtPickWorkspace();

    expect(el.querySelector('[data-testid="first-run-waiting"]')).not.toBeNull();
    expect(el.textContent).toBe('');
  });

  it('opens the app, with no buddy page in between, for someone who has a switch-buddy there', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Globex')]);
    let answer: (agents: unknown[]) => void = () => {};
    listManagedAgents.mockReturnValue(new Promise((resolve) => (answer = resolve)));

    const el = await renderAtPickWorkspace();
    await click(el, 'Globex');

    // The picker stays while the workspace's agents are read.
    expect(listManagedAgents).toHaveBeenCalledWith('srv-1');
    expect(onboardingStore.page).toBe('pickWorkspace');

    await act(async () => answer([{ name: 'switch-buddy-ada' }]));
    await vi.waitFor(() => expect(navigate).toHaveBeenCalledWith('server', { serverId: 'srv-1' }));
    expect(el.textContent).not.toContain('Meet switch-buddy');
  });

  it('goes on to the buddy page when the agents there cannot be read', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    listManagedAgents.mockRejectedValue(new Error('gateway unreachable'));

    await renderAtPickWorkspace();

    expect(onboardingStore.page).toBe('meetBuddy');
  });

  it('names organizations, with the workspace only where one has several', async () => {
    resolveWorkspaces.mockResolvedValue([
      workspace('ws-1', 'Default', 'Acme'),
      workspace('ws-2', 'Default', 'Globex'),
      workspace('ws-3', 'Research', 'Globex'),
    ]);

    const el = await renderAtPickWorkspace();

    expect(el.textContent).toContain('Choose your organization');
    expect(el.textContent).not.toContain('Choose your workspace');
    const rows = [...el.querySelectorAll('li')].map((row) => row.textContent);
    expect(rows).toEqual([
      'AAcmememberOpen',
      'GGlobexDefaultmemberOpen',
      'GGlobexResearchmemberOpen',
    ]);
  });

  it('names the organization of a workspace open to your e-mail domain', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      workspaceId: 'ws-1',
    });
    listJoinableWorkspaces.mockResolvedValue({
      kind: 'listed',
      workspaces: [
        {
          tenantId: 't-9',
          workspaceName: 'Default',
          organizationName: 'Initech',
          domain: 'acme.example',
        },
      ],
    });

    const el = await renderAtPickWorkspace();

    expect(el.textContent).toContain('Choose your organization');
    const rows = [...el.querySelectorAll('li')].map((row) => row.textContent);
    expect(rows).toEqual(['IInitechOpen to anyone at acme.exampleJoin']);
  });

  it('does not ask a question with one answer', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);

    const el = await renderAtPickWorkspace();

    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(onboardingStore.page).toBe('meetBuddy');
    expect(el.textContent).toContain('Meet switch-buddy');
  });

  it('goes straight to creating one when the account is in none', async () => {
    resolveWorkspaces.mockResolvedValue([]);

    const el = await renderAtPickWorkspace();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).toContain('Set up your organization');
    // Nothing behind it: the picker had no list to return to.
    expect([...el.querySelectorAll('button')].map((b) => b.textContent)).not.toContain('Back');
  });

  it('offers no way to create one where the server says the account may not', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      workspaceId: 'ws-1',
    });

    const el = await renderAtPickWorkspace();

    expect(el.textContent).toContain('Acme');
    expect(el.textContent).not.toContain('Set up a new organization');
  });

  it('asks for an invitation rather than creating one when in none and refused', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      workspaceId: 'ws-1',
    });

    const el = await renderAtPickWorkspace();

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(el.textContent).toContain('Ask a workspace admin to invite you.');
    expect(el.textContent).not.toContain('Set up a new organization');
    // An invite link is the way in, as on the dashboard.
    expect(el.querySelector('#invite-link')).not.toBeNull();
  });

  it('says the organizations could not be checked, rather than asking for an invitation', async () => {
    // Where organizations live in the shared directory, an unreadable directory
    // also leaves the account unable to create: a failure, not an answer.
    resolveWorkspaces.mockResolvedValue([]);
    const unreadable = {
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsUnreadable: true,
      inUnfollowedOrganization: false,
      workspaceId: 'ws-1',
    };
    workspaceCreation.mockResolvedValueOnce(unreadable);

    const el = await renderAtPickWorkspace();

    expect(el.textContent).toContain('couldn’t reach your organization’s account');
    expect(el.textContent).not.toContain('Ask a workspace admin to invite you.');
    workspaceCreation.mockResolvedValueOnce({
      ...unreadable,
      canCreate: true,
      organizationsUnreadable: false,
    });
    await click(el, 'Retry');

    expect(el.textContent).toContain('Set up a new organization');
  });

  it('says the organization could not be connected, and how to go on', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsUnreadable: false,
      inUnfollowedOrganization: true,
      workspaceId: 'ws-1',
    });

    const el = await renderAtPickWorkspace();

    expect(el.textContent).toContain('couldn’t connect your organization. Sign in again');
    expect([...el.querySelectorAll('button')].map((b) => b.textContent)).toContain('Back');
  });

  it('signs in again from there, and goes on with what the fresh sign-in brings', async () => {
    resolveWorkspaces.mockResolvedValueOnce([]);
    workspaceCreation.mockResolvedValueOnce({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsUnreadable: false,
      inUnfollowedOrganization: true,
      workspaceId: 'ws-1',
    });

    const el = await renderAtPickWorkspace();
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    await click(el, 'Sign in again');

    expect(oidcLogin).toHaveBeenCalledWith('srv-1', null, null);
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(onboardingStore.page).toBe('meetBuddy');
  });

  it('stays put, and asks nothing again, when the fresh sign-in is closed', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsUnreadable: false,
      inUnfollowedOrganization: true,
      workspaceId: 'ws-1',
    });
    oidcLogin.mockResolvedValue(false);

    const el = await renderAtPickWorkspace();
    await click(el, 'Sign in again');

    expect(resolveWorkspaces).toHaveBeenCalledTimes(1);
    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(el.textContent).toContain('couldn’t connect your organization');
  });

  it('lists the organizations you are still in without a workspace, and leaves one', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);
    listOrganizationsWithoutWorkspace
      .mockResolvedValueOnce({
        kind: 'listed',
        organizations: [{ id: 'org-old', name: 'Old Co' }],
      })
      .mockResolvedValue({ kind: 'listed', organizations: [] });

    const el = await renderAtPickWorkspace();
    expect(el.textContent).toContain('You’re still in Old Co, though in none of its workspaces.');
    await click(el, 'Leave');
    // Asked first: its admins have to invite the person back.
    expect(leaveOrganization).not.toHaveBeenCalled();
    expect(el.textContent).toContain('Leave Old Co?');
    const confirm = [
      ...el.querySelectorAll<HTMLButtonElement>(
        '[data-testid="organizations-without-workspace"] button'
      ),
    ].find((b) => b.textContent?.trim() === 'Leave');
    await act(async () => confirm!.click());
    await settle();

    // In none of its workspaces, there is nothing of the person's to delete.
    expect(leaveOrganization).toHaveBeenCalledWith({
      serverId: 'srv-1',
      organizationId: 'org-old',
      deleteOwned: false,
    });
    expect(el.textContent).toContain('You left Old Co.');
    expect(el.textContent).not.toContain('You’re still in Old Co');
  });

  /**
   * Leaving the only organization the account had a workspace in opens this
   * picker as a first run. Opened as from the app, it offered Back to the app,
   * which landed on the workspace just left and was refused on every read.
   */
  /**
   * Leaving the only organization the account had a workspace in leaves only
   * that workspace's row, which can no longer be opened, and opens this
   * picker as a first run. Back to the app, or Finish later, landed on that
   * row: refused on every read, with no way back out.
   */
  it('offers no way back out to the workspace just left when opened as a first run after leaving', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    held.rows = [{ ...workspace('ws-left', 'Acme'), role: null }];
    onboardingStore.reset();
    onboardingStore.connected(SERVER as never, 'external', true);

    const el = await renderFlow();

    // In no workspace, the picker goes straight on to setting one up.
    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).not.toContain('Back to the app');
    expect(el.textContent).not.toContain('Finish later');

    // Opened from the app with a workspace elsewhere to return to, it does.
    onboardingStore.startFromApp(SERVER as never, 'external', true, 'ws-elsewhere');
    const fromApp = await renderFlow();
    expect(fromApp.textContent).toContain('Back to the app');
  });

  // The server's own first row, not yet matched to a workspace, can be opened:
  // a first sign-up there may still finish later, as before.
  it('still offers Finish later to a first sign-up with no workspace yet', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    held.rows = [{ ...workspace('ws-first', 'switch.example.com'), tenantId: null, role: null }];
    onboardingStore.reset();
    onboardingStore.connected(SERVER as never, 'external', true);

    const el = await renderFlow();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).toContain('Finish later');
  });

  it('leaves the organizations section out on a server too old to list them', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);
    listOrganizationsWithoutWorkspace.mockResolvedValue({ kind: 'unsupported' });

    const el = await renderAtPickWorkspace();

    expect(el.querySelector('[data-testid="organizations-without-workspace"]')).toBeNull();
    expect(el.textContent).not.toContain('Leave');
  });

  it('goes back by a button and not only by a chevron', async () => {
    // The full-window pages have no step pager: Back is the way back.
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);

    const el = await renderAtPickWorkspace();
    await click(el, 'Back');

    expect(onboardingStore.page).toBe('signIn');
  });

  /**
   * Leaving while a workspace is being entered lands the user two pages on when
   * it resolves — back on the sign-in, and then thrown forward out of it.
   */
  it('holds the way back shut while a workspace is being opened', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);
    const opening = deferred<void>();
    setActiveWorkspace.mockReturnValue(opening.promise);

    const el = await renderAtPickWorkspace();
    await click(el, 'Acme');

    const back = [...el.querySelectorAll<HTMLButtonElement>('button')].find(
      (b) => b.textContent?.trim() === 'Back'
    )!;
    expect(back.disabled).toBe(true);

    opening.resolve();
    await settle();
  });

  it('says the server could not be asked, rather than treating it as no workspaces', async () => {
    // Conflating the two would offer to create a second workspace to someone
    // who already has one.
    resolveWorkspaces.mockRejectedValue(new Error('gateway unreachable'));

    const el = await renderAtPickWorkspace();

    expect(el.textContent).toContain('switch.example.com');
    expect(el.textContent).toContain('Retry');
    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(el.textContent).not.toContain('Set up your organization');
  });

  it('names the organization field, so the label reads out with the input', async () => {
    resolveWorkspaces.mockResolvedValue([]);

    const el = await renderAtPickWorkspace();

    const label = [...el.querySelectorAll('label')].find(
      (l) => l.textContent === 'Organization name'
    );
    expect(label?.htmlFor).toBeTruthy();
    expect(el.querySelector(`#${label!.htmlFor}`)?.tagName).toBe('INPUT');
  });

  it('creates an organization and carries on into its workspace', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    createWorkspace.mockResolvedValue(workspace('ws-9', 'Acme'));

    const el = await renderAtPickWorkspace();
    await typeName(el, '  Acme  ');
    await click(el, 'Create organization');

    expect(createWorkspace).toHaveBeenCalledWith('srv-1', 'Acme');
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-9');
    expect(onboardingStore.page).toBe('meetBuddy');
  });

  /**
   * The workspace exists on the server from the moment Create returns. Asking
   * again would send back a name it has just taken and earn a conflict that
   * reads as the name being refused — and on this page, reached because the
   * account is in no workspace at all, there is no Back either.
   */
  it('offers to open the workspace it already made rather than creating it twice', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    createWorkspace.mockResolvedValue(workspace('ws-9', 'Acme'));
    setActiveWorkspace.mockRejectedValueOnce(new Error('could not switch'));

    const el = await renderAtPickWorkspace();
    await typeName(el, 'Acme');
    await click(el, 'Create organization');

    expect(el.textContent).toContain('could not be moved into it');
    expect(el.textContent).toContain('could not switch');

    setActiveWorkspace.mockResolvedValue(undefined);
    await click(el, 'Open workspace');

    expect(createWorkspace).toHaveBeenCalledTimes(1);
    expect(onboardingStore.page).toBe('meetBuddy');
  });

  it('keeps the form and says why when the name is refused', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    createWorkspace.mockRejectedValue(new Error('That name is already taken.'));

    const el = await renderAtPickWorkspace();
    await typeName(el, 'Acme');
    await click(el, 'Create organization');

    expect(el.textContent).toContain('already taken');
    expect(onboardingStore.page).toBe('createWorkspace');
  });

  /**
   * The workspace stays where it is once made, whatever happens to the page:
   * Settings takes the window away from the flow, and drawing the page again
   * must not offer to make it a second time.
   */
  it('still offers to open the workspace it made after the page is drawn again', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    createWorkspace.mockResolvedValue(workspace('ws-9', 'Acme'));
    setActiveWorkspace.mockRejectedValueOnce(new Error('could not switch'));

    let el = await renderAtPickWorkspace();
    await typeName(el, 'Acme');
    await click(el, 'Create organization');
    el = await renderFlow();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).toContain('Acme was created on switch.example.com');
    setActiveWorkspace.mockResolvedValue(undefined);
    await click(el, 'Open workspace');

    expect(createWorkspace).toHaveBeenCalledTimes(1);
    expect(setActiveWorkspace).toHaveBeenLastCalledWith('ws-9');
    expect(onboardingStore.page).toBe('meetBuddy');
    expect(onboardingStore.createdOn('srv-1')).toBeNull();
  });

  it('holds back a name the organization rules refuse, before asking the server', async () => {
    resolveWorkspaces.mockResolvedValue([]);

    const el = await renderAtPickWorkspace();
    await typeName(el, 'Acme "Labs"');

    expect(el.textContent).toContain('A name can\'t contain " or \\.');
    const create = [...el.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
      b.textContent?.includes('Create organization')
    );
    expect(create?.disabled).toBe(true);
    expect(createWorkspace).not.toHaveBeenCalled();
  });

  it('joins with an invite link instead, and carries on into that workspace', async () => {
    resolveWorkspaces.mockResolvedValue([]);
    acceptInvitation.mockResolvedValue(workspace('ws-7', 'Skunkworks'));

    const el = await renderAtPickWorkspace();
    expect(el.querySelector('#invite-link')).toBeNull();
    await click(el, 'Join with invite link');
    // The invite link slides in once the form to create one has slid out.
    const input = await vi.waitFor(() => {
      const found = el.querySelector<HTMLInputElement>('#invite-link');
      expect(found, 'no invite link field').not.toBeNull();
      return found!;
    });
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    await act(async () => {
      setter.call(input, 'https://switch.example.com/invite#token=tok-123');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click(el, 'Join with invite');

    expect(acceptInvitation).toHaveBeenCalledWith('srv-1', 'tok-123');
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-7');
    expect(onboardingStore.page).toBe('meetBuddy');
    expect(createWorkspace).not.toHaveBeenCalled();
  });
  it('offers no invite link where organizations live in the shared account', async () => {
    // As on the dashboard there: its own invitation email is the way in.
    resolveWorkspaces.mockResolvedValue([]);
    workspaceCreation.mockResolvedValue({
      canCreate: true,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsInDirectory: true,
      workspaceId: 'ws-1',
    });

    const el = await renderAtPickWorkspace();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).not.toContain('Join with invite link');
    expect(el.querySelector('#invite-link')).toBeNull();
  });
});

describe('in no organization where organizations live in the shared account', () => {
  it('says what the dashboard says, offers a fresh sign-in, and no invite link', async () => {
    resolveWorkspaces.mockResolvedValueOnce([]);
    workspaceCreation.mockResolvedValueOnce({
      canCreate: false,
      canAddWorkspace: false,
      oneWorkspacePerOrganization: true,
      organizations: true,
      organizationsUnreadable: false,
      inUnfollowedOrganization: false,
      organizationsInDirectory: true,
      workspaceId: 'ws-1',
    });

    const el = await renderAtPickWorkspace();

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(el.textContent).toContain(
      'Ask an admin of your organization to invite you. If you’ve just been invited or added, sign in again to pick it up.'
    );
    expect(el.textContent).not.toContain('Ask a workspace admin to invite you.');
    expect(el.querySelector('#invite-link')).toBeNull();

    // Invited since: the fresh sign-in brings the organization's workspace.
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme')]);
    await click(el, 'Sign in again');

    expect(oidcLogin).toHaveBeenCalledWith('srv-1', null, null);
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
  });
});

describe('a first run picked up at launch', () => {
  it('ends, rather than asking for an address, when its server has been removed since', async () => {
    runInAction(() => {
      onboardingStore.serverId = 'srv-removed';
      onboardingStore.page = 'pickWorkspace';
      onboardingStore.begun = true;
      onboardingStore.resumed = true;
    });

    const el = await renderFlow();

    expect(onboardingStore.inProgress).toBe(false);
    expect(onboardingStore.serverId).toBeNull();
    expect(el.textContent).not.toContain('Server address');
    expect(resolveWorkspaces).not.toHaveBeenCalled();
  });

  it('carries on at the picker on a server that is still there', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);
    runInAction(() => {
      onboardingStore.serverId = SERVER.id;
      onboardingStore.page = 'pickWorkspace';
      onboardingStore.begun = true;
      onboardingStore.resumed = true;
    });

    const el = await renderFlow();

    expect(el.textContent).toContain('Choose your workspace');
    expect(resolveWorkspaces).toHaveBeenCalledWith('srv-1');
  });

  it('stays in the flow when walked back past the pages that draw its server', async () => {
    resolveWorkspaces.mockResolvedValue([workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunk')]);
    runInAction(() => {
      onboardingStore.serverId = SERVER.id;
      onboardingStore.via = 'local';
      onboardingStore.page = 'pickWorkspace';
      onboardingStore.begun = true;
      onboardingStore.resumed = true;
    });

    const el = await renderFlow();
    await click(el, 'Back');

    expect(onboardingStore.page).toBe('howToRun');
    expect(onboardingStore.inProgress).toBe(true);
    expect(onboardingStore.serverId).toBe('srv-1');
  });
});
