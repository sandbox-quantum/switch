/**
 * What a server asks of a person after they sign in, on the way to their
 * first workspace: the license, the organization, the team questions, then
 * switch-buddy, as its web dashboard asks them.
 *
 * Each test runs the flow against a stand-in server whose answers move as the
 * person goes, so what is asked is always what the server says is still
 * missing: one test per kind of server, then the ways of arriving part-way
 * (picking up after a restart, a second computer, an organization made on the
 * dashboard, joining one).
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const onboardingState = vi.hoisted(() => vi.fn());
const acceptLicense = vi.hoisted(() => vi.fn());
const answerTeamSurvey = vi.hoisted(() => vi.fn());
const resolveWorkspaces = vi.hoisted(() => vi.fn());
const workspaceCreation = vi.hoisted(() => vi.fn());
const listPendingInvitations = vi.hoisted(() => vi.fn());
const listJoinableWorkspaces = vi.hoisted(() => vi.fn());
const listOrganizationsWithoutWorkspace = vi.hoisted(() => vi.fn());
const createWorkspace = vi.hoisted(() => vi.fn());
const setActiveWorkspace = vi.hoisted(() => vi.fn());
const oidcLogin = vi.hoisted(() => vi.fn());
const report = vi.hoisted(() => vi.fn());
const authConfig = vi.hoisted(() => ({ testServer: false }));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
  // buddy's frame types its lines out before the card; asked for reduced
  // motion before anything renders, it is drawn at rest. Motion reads the
  // setting once per page load.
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
      onboardingState,
      acceptLicense,
      answerTeamSurvey,
      resolveWorkspaces,
      workspaceCreation,
      listPendingInvitations,
      listJoinableWorkspaces,
      listOrganizationsWithoutWorkspace,
      leaveOrganization: () => Promise.resolve(),
      switchCloud: () => Promise.resolve(null),
    },
    embeddedController: { precheckProviders: () => {} },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

const active = vi.hoisted(() => ({ workspaceId: null as string | null }));

vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspaceCreationKey: (serverId: string, workspaceId: string | null) => [
    'workspace-creation',
    serverId,
    workspaceId,
  ],
  workspacesStore: {
    setActive: setActiveWorkspace,
    create: createWorkspace,
    idOnServerInScope: () => active.workspaceId,
    onServer: () => [],
  },
}));

const SERVER = vi.hoisted(() => ({
  id: 'srv-1',
  name: 'Switch Cloud',
  url: 'https://cloud.example.com',
  dashboardUrl: 'https://cloud.example.com',
}));

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    setActive: vi.fn(),
    serverById: (id: string | null) => (id === SERVER.id ? SERVER : null),
    statusFor: () => ({
      serverId: SERVER.id,
      connected: true,
      user: { id: 'user-1', name: 'ada lovelace', email: 'ada@example.test', role: 'member' },
    }),
    isConnected: () => true,
    signInError: () => null,
    authConfigFor: () => ({ testAccountResetEnabled: authConfig.testServer }),
    ensureAuthConfig: async () => {},
    oidcLogin,
  },
}));

// With the way out the flow offers on getting started, as its frame draws it.
vi.mock('@renderer/features/switch-buddy/buddy-step', async () => {
  const { useWizardExit } = await import('@renderer/lib/ui/wizard-frame');
  return {
    BuddyStep: () => {
      const exit = useWizardExit();
      return (
        <div>
          Meet switch-buddy
          {exit && <button type="button">{exit.label}</button>}
        </div>
      );
    },
  };
});

vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: vi.fn() }),
}));

vi.mock('@renderer/lib/telemetry/report', () => ({ report }));

import { runInAction } from 'mobx';
import { OnboardingFlow } from '@renderer/features/onboarding/onboarding-flow';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import type { OnboardingState } from '@shared/core/switch-servers/onboarding';
import { RpcError } from '@shared/lib/ipc/rpc-error';

const LICENSES: Record<string, string> = {
  v1: 'Switch License\nVersion 1',
  v2: 'Switch License\nVersion 2\n\nTERMS AND CONDITIONS FOR USE',
  v3: 'Switch License\nVersion 3, as amended',
};

const CHOICES = {
  companySize: ['1-10', '11-50'],
  role: ['Engineer', 'Founder'],
  useCases: ['Coding agents', 'Research'],
  heardFrom: ['A friend', 'Search'],
};

function workspace(id: string, name: string) {
  return {
    id,
    serverId: SERVER.id,
    name,
    tenantId: `tenant-${id}`,
    slug: name.toLowerCase(),
    role: 'owner' as const,
    organizationId: null,
    organizationName: null,
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
  };
}

type Workspace = ReturnType<typeof workspace>;

/** The server as the person's answers leave it. */
type ServerState = {
  /** `gateway_onboarding`: it onboards people, so asks the license and the team questions. */
  onboarding: boolean;
  /** Its organizations live in the shared directory, so it asks the license and creates slowly. */
  directory: boolean;
  /** Older than the routes these steps read: every one of them a 404. */
  old: boolean;
  licenseVersion: string;
  acceptedVersion: string | null;
  workspaces: Workspace[];
  /** The person created an organization, so is asked about their team. */
  createdOrganization: boolean;
  surveyAnswered: boolean;
};

let server: ServerState;

function serverKind(kind: Partial<ServerState>): void {
  server = {
    onboarding: false,
    directory: false,
    old: false,
    licenseVersion: 'v2',
    acceptedVersion: null,
    workspaces: [],
    createdOrganization: false,
    surveyAnswered: false,
    ...kind,
  };
}

/** `onboardingState` as the main process answers it from this server. */
function stepsAsked(): OnboardingState {
  if (server.old) return { license: null, teamSurvey: null };
  const license =
    (server.onboarding || server.directory) && server.acceptedVersion !== server.licenseVersion
      ? {
          version: server.licenseVersion,
          text: LICENSES[server.licenseVersion]!,
          reason: server.acceptedVersion === null ? ('first' as const) : ('changed' as const),
        }
      : null;
  const teamSurvey =
    server.onboarding &&
    server.workspaces.length > 0 &&
    server.createdOrganization &&
    !server.surveyAnswered
      ? { choices: CHOICES }
      : null;
  return { license, teamSurvey };
}

function rpcError(code: string, message: string, data: Record<string, unknown>): RpcError {
  return new RpcError({ __switchConsoleRpcError: true, code, message, data });
}

function directorySignInRequired(): RpcError {
  return rpcError(
    'DirectorySignInRequiredError',
    'Sign in again to set up your organization: your sign-in is too old to create one.',
    { kind: 'http', status: 403, code: 'directory_sign_in_required', organizationId: null }
  );
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  serverKind({});
  active.workspaceId = null;
  sessionStorage.clear();
  onboardingState.mockReset().mockImplementation(async () => stepsAsked());
  acceptLicense.mockReset().mockImplementation(async ({ version }: { version: string }) => {
    if (version !== server.licenseVersion)
      throw rpcError('GatewayError', 'Switch gateway returned 409', {
        kind: 'http',
        status: 409,
        detail: 'The license has changed since it was shown. Read it again before accepting.',
      });
    server.acceptedVersion = version;
  });
  answerTeamSurvey.mockReset().mockImplementation(async () => {
    server.surveyAnswered = true;
  });
  resolveWorkspaces.mockReset().mockImplementation(async () => server.workspaces);
  workspaceCreation.mockReset().mockImplementation(async () => ({
    canCreate: true,
    canAddWorkspace: false,
    oneWorkspacePerOrganization: true,
    organizations: !server.old,
    organizationsUnreadable: false,
    inUnfollowedOrganization: false,
  }));
  listPendingInvitations
    .mockReset()
    .mockImplementation(async () =>
      server.old ? { kind: 'unsupported' } : { kind: 'listed', invitations: [] }
    );
  listJoinableWorkspaces
    .mockReset()
    .mockImplementation(async () =>
      server.old ? { kind: 'unsupported' } : { kind: 'listed', workspaces: [] }
    );
  listOrganizationsWithoutWorkspace
    .mockReset()
    .mockImplementation(async () =>
      server.old ? { kind: 'unsupported' } : { kind: 'listed', organizations: [] }
    );
  createWorkspace.mockReset().mockImplementation(async (_serverId: string, name: string) => {
    const made = workspace(`ws-${server.workspaces.length + 1}`, name);
    server.workspaces.push(made);
    server.createdOrganization = true;
    return made;
  });
  setActiveWorkspace.mockReset().mockImplementation(async (id: string) => {
    active.workspaceId = id;
  });
  oidcLogin.mockReset().mockResolvedValue(true);
  report.mockReset();
  onboardingStore.reset();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
  onboardingStore.reset();
});

/** The flow as it is just after signing in to Switch Cloud. */
async function renderSignedIn(): Promise<HTMLDivElement> {
  onboardingStore.connected(SERVER as never, 'cloud', false);
  onboardingStore.goTo('pickWorkspace');
  return renderFlow();
}

/** The flow as a launch picks it up from where the last one stopped. */
async function renderResumedAt(page: 'pickWorkspace' | 'meetBuddy'): Promise<HTMLDivElement> {
  runInAction(() => {
    onboardingStore.serverId = SERVER.id;
    onboardingStore.via = 'cloud';
    onboardingStore.page = page;
    onboardingStore.begun = true;
    onboardingStore.resumed = true;
  });
  return renderFlow();
}

async function renderFlow(): Promise<HTMLDivElement> {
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

async function settle(): Promise<void> {
  for (let i = 0; i < 25; i++) await act(async () => await Promise.resolve());
}

async function click(el: HTMLElement, text: string): Promise<void> {
  const found = [...el.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
    b.textContent?.includes(text)
  );
  expect(found, `nothing to click named ${text}`).toBeDefined();
  await act(async () => found!.click());
  await settle();
}

async function type(input: HTMLInputElement, value: string): Promise<void> {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function acceptTheLicense(el: HTMLElement): Promise<void> {
  await click(el, 'I have reviewed and accept the license');
}

async function createOrganization(el: HTMLElement, name: string): Promise<void> {
  const field = el.querySelector<HTMLInputElement>('#org-name');
  expect(field, 'no organization name field').not.toBeNull();
  await type(field!, name);
  await click(el, 'Create organization');
}

async function answerTheTeamQuestions(el: HTMLElement): Promise<void> {
  const radio = (label: string) =>
    [...el.querySelectorAll<HTMLButtonElement>('[role="radio"]')].find(
      (b) => b.textContent === label
    )!;
  await act(async () => radio('11-50').click());
  await act(async () => radio('Founder').click());
  await click(el, 'Next');
  // The use cases slide in once the first half of the questions has slid out.
  const useCase = await vi.waitFor(() => {
    const found = [...el.querySelectorAll('label')].find((l) =>
      l.textContent?.includes('Coding agents')
    );
    expect(found, 'no use case to pick').toBeDefined();
    return found;
  });
  await act(async () => useCase!.querySelector('input')!.click());
  await click(el, 'Continue');
}

/** Which first-run actions were reported, as `action:outcome`, in order. */
function actionsReported(): string[] {
  return report.mock.calls
    .filter(([event]) => event === 'onboarding_action')
    .map(([, props]) => {
      const { action, outcome } = props as { action: string; outcome: string };
      return `${action}:${outcome}`;
    });
}

/** Which first-run pages were reported, in order. */
function pagesReported(): string[] {
  return report.mock.calls
    .filter(([event]) => event === 'onboarding_page')
    .map(([, props]) => (props as { page: string }).page);
}

describe('a server that onboards people (Switch Cloud in development)', () => {
  beforeEach(() => serverKind({ onboarding: true }));

  it('asks the license, then the organization, then the team, then meets switch-buddy', async () => {
    const el = await renderSignedIn();

    expect(el.textContent).toContain('Hi Ada! I’ll be your buddy assistant');
    expect(el.textContent).toContain('First things first – the license.');
    expect(el.textContent).toContain('TERMS AND CONDITIONS FOR USE');
    expect(el.querySelector('[aria-label="Sign-up steps"]')).not.toBeNull();
    // Never accepted on the person's behalf.
    expect(acceptLicense).not.toHaveBeenCalled();

    await acceptTheLicense(el);
    expect(acceptLicense).toHaveBeenCalledWith({ serverId: 'srv-1', version: 'v2' });
    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).toContain('Thanks! Now let’s set up your organization.');
    expect(el.textContent).not.toContain('Tell us about your team');

    await createOrganization(el, 'Acme');
    expect(createWorkspace).toHaveBeenCalledWith('srv-1', 'Acme');
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(el.textContent).toContain('A few quick questions to get to know you.');
    expect(el.textContent).not.toContain('Meet switch-buddy');
    // Not reached while the team questions stand in front of it.
    expect(pagesReported()).not.toContain('meet_buddy');

    await answerTheTeamQuestions(el);
    expect(answerTeamSurvey).toHaveBeenCalledWith({
      serverId: 'srv-1',
      answers: {
        companySize: '11-50',
        role: 'Founder',
        useCases: ['Coding agents'],
        heardFrom: null,
      },
    });
    expect(el.textContent).toContain('Meet switch-buddy');
    expect(pagesReported()).toEqual(['license', 'create_workspace', 'team_survey', 'meet_buddy']);
    expect(actionsReported()).toEqual(
      expect.arrayContaining(['license_accepted:success', 'survey_answered:success'])
    );
  });

  it('shows the new text, and says it changed, when the license changed before the press', async () => {
    const el = await renderSignedIn();
    server.licenseVersion = 'v3';

    await acceptTheLicense(el);

    expect(el.textContent).toContain('Version 3, as amended');
    expect(el.textContent).toContain('The license Switch is offered under has changed.');
    await acceptTheLicense(el);
    expect(acceptLicense).toHaveBeenLastCalledWith({ serverId: 'srv-1', version: 'v3' });
    expect(onboardingStore.page).toBe('createWorkspace');
  });

  it('says it could not check, and offers to try again, rather than skipping a step', async () => {
    onboardingState.mockRejectedValueOnce(new Error('gateway unreachable'));

    const el = await renderSignedIn();

    expect(el.textContent).toContain('couldn’t check what Switch Cloud still needs from you');
    expect(el.textContent).toContain('gateway unreachable');
    expect(resolveWorkspaces).not.toHaveBeenCalled();
    await click(el, 'Try again');

    expect(el.textContent).toContain('First things first – the license.');
  });
});

describe('a server whose organizations live in the shared directory (production)', () => {
  beforeEach(() => serverKind({ directory: true }));

  it('asks the license, waits out the long create, and signs in again when asked to', async () => {
    let finishCreate!: (error: RpcError) => void;
    createWorkspace.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          finishCreate = reject;
        })
    );

    const el = await renderSignedIn();
    await acceptTheLicense(el);
    await createOrganization(el, 'Acme');

    expect(el.textContent).toContain('This can take up to a minute.');
    await act(async () => finishCreate(directorySignInRequired()));
    await settle();

    expect(el.textContent).toContain('your sign-in is too old to create one');
    expect(onboardingStore.page).toBe('createWorkspace');
    await click(el, 'Sign in again');

    expect(oidcLogin).toHaveBeenCalledWith('srv-1', null, null);
    expect(createWorkspace).toHaveBeenCalledTimes(2);
    expect(createWorkspace).toHaveBeenLastCalledWith('srv-1', 'Acme');
    // It does not onboard people, so there are no team questions.
    expect(el.textContent).toContain('Meet switch-buddy');
    expect(answerTeamSurvey).not.toHaveBeenCalled();
  });

  it('keeps the refusal and the name when the fresh sign-in is closed', async () => {
    createWorkspace.mockRejectedValueOnce(directorySignInRequired());
    oidcLogin.mockResolvedValue(false);

    const el = await renderSignedIn();
    await acceptTheLicense(el);
    await createOrganization(el, 'Acme');
    await click(el, 'Sign in again');

    expect(createWorkspace).toHaveBeenCalledTimes(1);
    expect(el.textContent).toContain('your sign-in is too old to create one');
    expect(el.querySelector<HTMLInputElement>('#org-name')!.value).toBe('Acme');
  });
});

describe('a self-hosted server that does not onboard people', () => {
  it('goes from signing in to the organization and on to switch-buddy, as before', async () => {
    const el = await renderSignedIn();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).not.toContain('Review the license');
    expect(el.querySelector('[aria-label="Sign-up steps"]')).toBeNull();
    await createOrganization(el, 'Acme');

    expect(el.textContent).toContain('Meet switch-buddy');
    expect(acceptLicense).not.toHaveBeenCalled();
    expect(answerTeamSurvey).not.toHaveBeenCalled();
  });

  it('offers no Finish later on getting started outside a test server, as the dashboard does', async () => {
    const el = await renderSignedIn();
    const labels = () => [...el.querySelectorAll('button')].map((b) => b.textContent ?? '');
    expect(labels()).toContain('Finish later');
    await createOrganization(el, 'Acme');
    expect(el.textContent).toContain('Meet switch-buddy');
    expect(labels()).not.toContain('Finish later');
  });

  it('offers Finish later on getting started on a test server', async () => {
    authConfig.testServer = true;
    try {
      const el = await renderSignedIn();
      await createOrganization(el, 'Acme');
      expect(el.textContent).toContain('Meet switch-buddy');
      expect([...el.querySelectorAll('button')].map((b) => b.textContent)).toContain(
        'Finish later'
      );
    } finally {
      authConfig.testServer = false;
    }
  });
});

describe('a server older than these steps', () => {
  beforeEach(() => serverKind({ old: true, onboarding: true }));

  it('skips the steps it cannot ask, and lists nothing it cannot answer for', async () => {
    const el = await renderSignedIn();

    expect(el.textContent).not.toContain('Review the license');
    expect(el.querySelector('[data-testid="organizations-without-workspace"]')).toBeNull();
    await createOrganization(el, 'Acme');

    expect(el.textContent).not.toContain('Tell us about your team');
    expect(el.textContent).toContain('Meet switch-buddy');
  });
});

describe('arriving part-way', () => {
  beforeEach(() => serverKind({ onboarding: true }));

  it('picks up at the license after a restart', async () => {
    const el = await renderResumedAt('pickWorkspace');

    expect(el.textContent).toContain('First things first – the license.');
  });

  it('picks up at the organization once the license was accepted before the restart', async () => {
    server.acceptedVersion = 'v2';

    const el = await renderResumedAt('pickWorkspace');

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).not.toContain('Review the license');
    expect(el.querySelector('#org-name')).not.toBeNull();
  });

  it('still asks the team questions when the organization was made before the restart', async () => {
    // Saved on the create page, which a launch reopens as the picker: it
    // finds the workspace and opens it, and the team questions come next.
    server.acceptedVersion = 'v2';
    server.workspaces = [workspace('ws-1', 'Acme')];
    server.createdOrganization = true;

    const el = await renderResumedAt('pickWorkspace');

    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(el.textContent).toContain('A few quick questions to get to know you.');
    expect(el.textContent).not.toContain('Meet switch-buddy');
  });

  it('picks up at the team questions after a restart', async () => {
    server.acceptedVersion = 'v2';
    server.workspaces = [workspace('ws-1', 'Acme')];
    server.createdOrganization = true;
    active.workspaceId = 'ws-1';

    const el = await renderResumedAt('meetBuddy');

    expect(el.textContent).toContain('A few quick questions to get to know you.');
  });

  it('picks up at switch-buddy once everything was answered before the restart', async () => {
    server.acceptedVersion = 'v2';
    server.workspaces = [workspace('ws-1', 'Acme')];
    server.createdOrganization = true;
    server.surveyAnswered = true;
    active.workspaceId = 'ws-1';

    const el = await renderResumedAt('meetBuddy');

    expect(el.textContent).toContain('Meet switch-buddy');
    expect(el.textContent).not.toContain('Review the license');
  });

  it('asks someone who joined only for the license that changed since they accepted it', async () => {
    server.acceptedVersion = 'v1';
    server.workspaces = [workspace('ws-1', 'Acme')];

    const el = await renderSignedIn();

    expect(el.textContent).toContain('The license Switch is offered under has changed.');
    expect(el.textContent).not.toContain('Hi Ada!');
    expect(el.querySelector('[aria-label="Sign-up steps"]')).toBeNull();
    await acceptTheLicense(el);

    // In a workspace already, and asked no team questions for joining one.
    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(el.textContent).toContain('Meet switch-buddy');
    expect(createWorkspace).not.toHaveBeenCalled();
  });

  it('still asks the team questions of someone who set up their organization on the dashboard', async () => {
    // A second computer, or the dashboard: the license accepted there, the
    // organization made there, and the team questions never answered.
    server.acceptedVersion = 'v2';
    server.workspaces = [workspace('ws-1', 'Acme')];
    server.createdOrganization = true;

    const el = await renderSignedIn();

    expect(el.textContent).not.toContain('Review the license');
    expect(el.textContent).toContain('A few quick questions to get to know you.');
    await answerTheTeamQuestions(el);

    expect(el.textContent).toContain('Meet switch-buddy');
    expect(createWorkspace).not.toHaveBeenCalled();
  });
});

/**
 * Every piece of text put on the page from now on, whether or not it is still
 * there: a page drawn for a moment and replaced before anyone could read it
 * is still caught.
 */
function watchPainted(): { painted: () => string; stop: () => void } {
  const texts: string[] = [];
  const keep = (records: MutationRecord[]) => {
    for (const record of records)
      for (const node of record.addedNodes) texts.push(node.textContent ?? '');
  };
  const observer = new MutationObserver(keep);
  observer.observe(document.body, { childList: true, subtree: true });
  return {
    painted: () => {
      keep(observer.takeRecords());
      return texts.join('\n');
    },
    stop: () => observer.disconnect(),
  };
}

const PICKER_TEXT = [
  'Choose your workspace',
  'Choose your organization',
  'Checking which workspaces you’re in',
];

describe('between the license and the organization', () => {
  beforeEach(() => serverKind({ onboarding: true }));

  it('keeps the license up while the workspaces are asked, and never draws the picker', async () => {
    // The first ask is held; any after it (the picker reading again) answers at once.
    let answerWorkspaces!: () => void;
    resolveWorkspaces.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answerWorkspaces = () => resolve(server.workspaces);
        })
    );
    const el = await renderSignedIn();
    const watch = watchPainted();

    await acceptTheLicense(el);
    // Accepted, and the workspaces still being asked: the license stays.
    expect(acceptLicense).toHaveBeenCalledOnce();
    expect(el.textContent).toContain('TERMS AND CONDITIONS FOR USE');
    expect(onboardingState).toHaveBeenCalledOnce();

    await act(async () => answerWorkspaces());
    await settle();

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.textContent).toContain('Thanks! Now let’s set up your organization.');
    const painted = watch.painted();
    watch.stop();
    for (const text of PICKER_TEXT) expect(painted).not.toContain(text);
  });
});

describe('a first run picked up at the picker', () => {
  beforeEach(() => serverKind({ onboarding: true, acceptedVersion: 'v2' }));

  it('goes on to the organization without drawing the picker first', async () => {
    const watch = watchPainted();

    const el = await renderResumedAt('pickWorkspace');

    expect(onboardingStore.page).toBe('createWorkspace');
    expect(el.querySelector('#org-name')).not.toBeNull();
    const painted = watch.painted();
    watch.stop();
    for (const text of PICKER_TEXT) expect(painted).not.toContain(text);
  });

  it('goes into the one workspace there is without drawing the picker first', async () => {
    server.workspaces = [workspace('ws-1', 'Acme')];
    server.createdOrganization = true;
    server.surveyAnswered = true;
    const watch = watchPainted();

    const el = await renderResumedAt('pickWorkspace');

    expect(setActiveWorkspace).toHaveBeenCalledWith('ws-1');
    expect(el.textContent).toContain('Meet switch-buddy');
    const painted = watch.painted();
    watch.stop();
    for (const text of PICKER_TEXT) expect(painted).not.toContain(text);
  });

  it('still shows the choice when there is one to make', async () => {
    server.workspaces = [workspace('ws-1', 'Acme'), workspace('ws-2', 'Skunkworks')];

    const el = await renderResumedAt('pickWorkspace');

    expect(el.textContent).toContain('Choose your workspace');
    expect(el.textContent).toContain('Skunkworks');
  });
});
