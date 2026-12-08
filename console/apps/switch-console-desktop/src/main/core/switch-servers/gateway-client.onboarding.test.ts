import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { serializeRpcError } from '@shared/lib/ipc/rpc-error';

const getSessionCookie = vi.hoisted(() => vi.fn());
const setSessionCookie = vi.hoisted(() => vi.fn());
const extractAuthCookie = vi.hoisted(() => vi.fn((_cookies: string[]): string | null => null));

vi.mock('@main/core/managed-switch-server/managed-server-status', () => ({
  managedServerHostBlocked: () => null,
  managedServerStoppedPhase: () => null,
  noteManagedServerUnanswered: () => undefined,
}));
vi.mock('./servers-store', () => ({ getSessionCookie, setSessionCookie }));
vi.mock('./auth', () => ({
  refreshSession: vi.fn(),
  reauthenticateManagedServer: vi.fn(),
  extractAuthCookie,
}));
vi.mock('./console-identity', () => ({ consoleIdentityHeaders: async () => ({}) }));

const {
  answerTeamSurvey,
  createOrganization,
  DirectorySignInRequiredError,
  fetchDirectoryOrganization,
  fetchLeavePreview,
  fetchLicenseStep,
  fetchMyOrganizations,
  fetchOnboardingSteps,
  fetchOrganizationsWithoutWorkspace,
  fetchTeamSurveyStep,
  GatewayError,
  gatewayFetch,
  inviteToOrganization,
  leaveOrganization,
} = await import('./gateway-client');

const SERVER = {
  id: 'srv-1',
  name: 'S',
  url: 'https://switch.example.com',
  dashboardUrl: null,
  managed: false,
} as never;

function makeJwt(secondsFromNow: number): string {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url');
  const exp = Math.floor(Date.now() / 1000) + secondsFromNow;
  const payload = Buffer.from(JSON.stringify({ sub: 'u1', exp })).toString('base64url');
  return `${header}.${payload}.sig`;
}

function response(status: number, body: unknown): Response {
  return {
    status,
    ok: status < 400,
    json: async () => body,
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

const NOT_FOUND = () => response(404, { detail: 'Not Found' });

const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => response(200, {}));

/** Answer each route from `routes`, by path; any other request fails the test. */
function serve(routes: Record<string, () => Response>): void {
  fetchMock.mockImplementation(async (url: string) => {
    const path = new URL(url).pathname.replace(/^\/gateway/, '');
    const answer = routes[path];
    if (!answer) throw new Error(`unexpected request to ${path}`);
    return answer();
  });
}

function requestedPaths(): string[] {
  return fetchMock.mock.calls.map(([url]) => new URL(url).pathname.replace(/^\/gateway/, ''));
}

beforeEach(() => {
  vi.clearAllMocks();
  getSessionCookie.mockResolvedValue(makeJwt(2 * 60 * 60));
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('which first-run steps a server asks', () => {
  const flags = (onboarding: boolean) => () =>
    response(200, {
      flags: [
        { key: 'agent_management', enabled: true },
        { key: 'gateway_onboarding', enabled: onboarding },
      ],
    });

  it('asks the license and the team survey where it onboards people', async () => {
    serve({
      '/feature-flags': flags(true),
      '/auth/session': () => response(200, { organizations_in_directory: false }),
    });
    await expect(fetchOnboardingSteps(SERVER)).resolves.toEqual({
      license: true,
      teamSurvey: true,
    });
  });

  it('asks only the license where organizations live in the shared directory', async () => {
    serve({
      '/feature-flags': flags(false),
      '/auth/session': () => response(200, { organizations_in_directory: true }),
    });
    await expect(fetchOnboardingSteps(SERVER)).resolves.toEqual({
      license: true,
      teamSurvey: false,
    });
  });

  it('asks nothing of a server that does neither', async () => {
    serve({
      '/feature-flags': flags(false),
      '/auth/session': () => response(200, { organizations_in_directory: false }),
    });
    await expect(fetchOnboardingSteps(SERVER)).resolves.toEqual({
      license: false,
      teamSurvey: false,
    });
  });

  it('reads a server older than the flags route as onboarding nobody', async () => {
    serve({
      '/feature-flags': NOT_FOUND,
      '/auth/session': () => response(200, { organizations_in_directory: true }),
    });
    await expect(fetchOnboardingSteps(SERVER)).resolves.toEqual({
      license: true,
      teamSurvey: false,
    });
  });

  it('reads a server older than the session route or its field as keeping no directory', async () => {
    serve({ '/feature-flags': flags(false), '/auth/session': NOT_FOUND });
    await expect(fetchOnboardingSteps(SERVER)).resolves.toEqual({
      license: false,
      teamSurvey: false,
    });

    serve({ '/feature-flags': flags(false), '/auth/session': () => response(200, {}) });
    await expect(fetchOnboardingSteps(SERVER)).resolves.toEqual({
      license: false,
      teamSurvey: false,
    });
  });

  it('fails rather than skipping when the flags cannot be read', async () => {
    serve({
      '/feature-flags': () => response(500, { detail: 'boom' }),
      '/auth/session': () => response(200, { organizations_in_directory: false }),
    });
    await expect(fetchOnboardingSteps(SERVER)).rejects.toMatchObject({ status: 500 });
  });
});

describe('the license step', () => {
  const LICENSE = { version: 'v2', text: 'Apache License\nVersion 2.0' };

  it('shows the license to someone who never accepted one', async () => {
    serve({
      '/auth/me/license': () =>
        response(200, { version: 'v2', accepted_version: null, accepted_at: null }),
      '/license': () => response(200, LICENSE),
    });
    await expect(fetchLicenseStep(SERVER)).resolves.toEqual({ ...LICENSE, reason: 'first' });
  });

  it('shows it again, as changed, to someone who accepted an older version', async () => {
    serve({
      '/auth/me/license': () =>
        response(200, {
          version: 'v2',
          accepted_version: 'v1',
          accepted_at: '2026-11-30T00:00:00Z',
        }),
      '/license': () => response(200, LICENSE),
    });
    await expect(fetchLicenseStep(SERVER)).resolves.toEqual({ ...LICENSE, reason: 'changed' });
  });

  it('asks nothing, and reads no text, once the current version is accepted', async () => {
    serve({
      '/auth/me/license': () =>
        response(200, {
          version: 'v2',
          accepted_version: 'v2',
          accepted_at: '2026-11-30T00:00:00Z',
        }),
    });
    await expect(fetchLicenseStep(SERVER)).resolves.toBeNull();
    expect(requestedPaths()).toEqual(['/auth/me/license']);
  });

  it('skips the step on a server older than the acceptance route', async () => {
    serve({ '/auth/me/license': NOT_FOUND });
    await expect(fetchLicenseStep(SERVER)).resolves.toBeNull();
  });

  it('fails rather than skipping when the acceptance cannot be read', async () => {
    serve({
      '/auth/me/license': () => response(503, { detail: 'This server can’t read the license.' }),
    });
    await expect(fetchLicenseStep(SERVER)).rejects.toThrow('can’t read the license');
  });
});

describe('the team survey step', () => {
  const CHOICES = {
    company_size: ['1-10', '11-50'],
    role: ['Platform / DevOps', 'Other'],
    use_cases: ['Internal tools', 'Other'],
    heard_from: ['GitHub', 'Other'],
  };
  const SHOWN = {
    choices: {
      companySize: ['1-10', '11-50'],
      role: ['Platform / DevOps', 'Other'],
      useCases: ['Internal tools', 'Other'],
      heardFrom: ['GitHub', 'Other'],
    },
  };

  it('asks someone who created an organization and has not answered', async () => {
    serve({
      '/auth/me/team-survey': () =>
        response(200, { choices: CHOICES, answers: null, answered_at: null, asked: true }),
    });
    await expect(fetchTeamSurveyStep(SERVER)).resolves.toEqual(SHOWN);
  });

  it('asks nothing once answered, or of someone who joined an organization', async () => {
    serve({
      '/auth/me/team-survey': () =>
        response(200, {
          choices: CHOICES,
          answers: { company_size: '1-10', role: 'Other', use_cases: ['Other'], heard_from: null },
          answered_at: '2026-11-30T00:00:00Z',
          asked: true,
        }),
    });
    await expect(fetchTeamSurveyStep(SERVER)).resolves.toBeNull();

    serve({
      '/auth/me/team-survey': () =>
        response(200, { choices: CHOICES, answers: null, answered_at: null, asked: false }),
    });
    await expect(fetchTeamSurveyStep(SERVER)).resolves.toBeNull();
  });

  it('asks everyone unanswered on a server from before `asked` or the last question', async () => {
    const { heard_from: _heardFrom, ...older } = CHOICES;
    serve({
      '/auth/me/team-survey': () => response(200, { choices: older, answers: null }),
    });
    await expect(fetchTeamSurveyStep(SERVER)).resolves.toEqual({
      choices: { ...SHOWN.choices, heardFrom: [] },
    });
  });

  it('skips the step on a server older than the route', async () => {
    serve({ '/auth/me/team-survey': NOT_FOUND });
    await expect(fetchTeamSurveyStep(SERVER)).resolves.toBeNull();
  });

  it('fails rather than skipping when the survey cannot be read', async () => {
    serve({
      '/auth/me/team-survey': () =>
        response(403, {
          detail: { error: 'tenant_membership_unresolved', message: 'Not in one workspace.' },
        }),
    });
    await expect(fetchTeamSurveyStep(SERVER)).rejects.toMatchObject({
      status: 403,
      code: 'tenant_membership_unresolved',
    });

    serve({
      '/auth/me/team-survey': () =>
        response(200, { choices: { ...CHOICES, role: 'Other' }, answers: null, asked: true }),
    });
    await expect(fetchTeamSurveyStep(SERVER)).rejects.toThrow(
      "team questions Switch Console can't read"
    );
  });

  it('sends the answers in the server’s own field names', async () => {
    fetchMock.mockImplementation(async () =>
      response(200, { choices: CHOICES, answers: {}, asked: true })
    );

    await answerTeamSurvey(SERVER, {
      companySize: '1-10',
      role: 'Other',
      useCases: ['Internal tools', 'Other'],
      heardFrom: null,
    });

    const [url, init] = fetchMock.mock.calls.at(-1) as [string, RequestInit];
    expect(url).toMatch(/\/gateway\/auth\/me\/team-survey$/);
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual({
      company_size: '1-10',
      role: 'Other',
      use_cases: ['Internal tools', 'Other'],
      heard_from: null,
    });
  });
});

describe('organizations without a workspace', () => {
  it('lists the organizations the account may leave', async () => {
    serve({
      '/organizations/without-workspace': () =>
        response(200, [
          { id: 'o1', name: 'Acme' },
          { id: 'o2', name: 'Globex' },
        ]),
    });
    await expect(fetchOrganizationsWithoutWorkspace(SERVER)).resolves.toEqual({
      kind: 'listed',
      organizations: [
        { id: 'o1', name: 'Acme' },
        { id: 'o2', name: 'Globex' },
      ],
    });
  });

  it('keeps a server older than the route apart from one with none', async () => {
    serve({ '/organizations/without-workspace': NOT_FOUND });
    await expect(fetchOrganizationsWithoutWorkspace(SERVER)).resolves.toEqual({
      kind: 'unsupported',
    });

    serve({ '/organizations/without-workspace': () => response(200, []) });
    await expect(fetchOrganizationsWithoutWorkspace(SERVER)).resolves.toEqual({
      kind: 'listed',
      organizations: [],
    });
  });

  it('fails rather than answering none when the list cannot be read', async () => {
    serve({ '/organizations/without-workspace': () => response(503, { detail: 'down' }) });
    await expect(fetchOrganizationsWithoutWorkspace(SERVER)).rejects.toMatchObject({
      status: 503,
    });

    serve({ '/organizations/without-workspace': () => response(200, [{ id: 'o1' }]) });
    await expect(fetchOrganizationsWithoutWorkspace(SERVER)).rejects.toThrow(
      "organizations Switch Console can't read"
    );
  });

  it('leaves one by id, saying nothing is to be deleted, and raises the server’s refusal', async () => {
    serve({ '/organizations/o%201/leave': () => response(200, { left: true }) });
    await expect(leaveOrganization(SERVER, 'o 1', false)).resolves.toEqual({ warning: null });
    const [url, init] = fetchMock.mock.calls.at(-1) as [string, RequestInit];
    expect(url).toMatch(/\/gateway\/organizations\/o%201\/leave\?delete_owned=false$/);
    expect(init.method).toBe('POST');

    serve({
      '/organizations/o1/leave': () =>
        response(409, { detail: 'You’re still in its workspaces: Acme. Ask an admin.' }),
    });
    await expect(leaveOrganization(SERVER, 'o1', false)).rejects.toMatchObject({
      status: 409,
      detail: 'You’re still in its workspaces: Acme. Ask an admin.',
    });
  });
});

describe('leaving an organization', () => {
  const PREVIEW = {
    organization: { id: 'o1', name: 'Acme' },
    linked: true,
    workspaces: [
      {
        id: 't1',
        name: 'Acme',
        handed_over_to: { id: 'u2', name: 'Bo Admin', email: 'admin@example.test' },
      },
      { id: 't2', name: 'Labs', handed_over_to: null },
    ],
    belongings: {
      agents: ['notes-bot'],
      machines: 1,
      cloud_boxes: 1,
      service_connections: 2,
      rooms_kept: 1,
      handed_over: { rooms: 3 },
    },
    refusal: null,
  };

  it('lists the organizations of the account’s workspaces, then those it is in none of, once each', async () => {
    serve({
      '/organizations': () =>
        response(200, [
          { id: 'o1', name: 'Acme', role: 'member' },
          { id: 'o2', name: 'Globex', role: 'org_admin' },
        ]),
      '/organizations/without-workspace': () =>
        response(200, [
          { id: 'o2', name: 'Globex' },
          { id: 'o3', name: 'Old Co' },
        ]),
    });
    await expect(fetchMyOrganizations(SERVER)).resolves.toEqual({
      kind: 'listed',
      organizations: [
        { id: 'o1', name: 'Acme', inWorkspace: true },
        { id: 'o2', name: 'Globex', inWorkspace: true },
        { id: 'o3', name: 'Old Co', inWorkspace: false },
      ],
    });
  });

  it('answers unsupported from a server older than organizations, and lists the first alone from one older than the second', async () => {
    serve({ '/organizations': NOT_FOUND });
    await expect(fetchMyOrganizations(SERVER)).resolves.toEqual({ kind: 'unsupported' });

    serve({
      '/organizations': () => response(200, [{ id: 'o1', name: 'Acme' }]),
      '/organizations/without-workspace': NOT_FOUND,
    });
    await expect(fetchMyOrganizations(SERVER)).resolves.toEqual({
      kind: 'listed',
      organizations: [{ id: 'o1', name: 'Acme', inWorkspace: true }],
    });
  });

  it('fails rather than listing none when the organizations cannot be read', async () => {
    serve({ '/organizations': () => response(200, [{ id: 'o1' }]) });
    await expect(fetchMyOrganizations(SERVER)).rejects.toThrow(
      "organizations Switch Console can't read"
    );
  });

  it('reads what leaving would do, before anything changes', async () => {
    serve({ '/organizations/o%201/leave': () => response(200, PREVIEW) });
    await expect(fetchLeavePreview(SERVER, 'o 1')).resolves.toEqual({
      kind: 'preview',
      preview: {
        organization: { id: 'o1', name: 'Acme' },
        linked: true,
        workspaces: [
          {
            id: 't1',
            name: 'Acme',
            handedOverTo: { id: 'u2', name: 'Bo Admin', email: 'admin@example.test' },
          },
          { id: 't2', name: 'Labs', handedOverTo: null },
        ],
        belongings: {
          agents: ['notes-bot'],
          machines: 1,
          cloudBoxes: 1,
          serviceConnections: 2,
          roomsKept: 1,
          handedOver: { rooms: 3 },
        },
        refusal: null,
      },
    });
    const [, init] = fetchMock.mock.calls.at(-1) as [string, RequestInit];
    expect(init.method ?? 'GET').toBe('GET');
  });

  it('reads a server with only the leave itself as unsupported, and raises not being a member', async () => {
    serve({ '/organizations/o1/leave': () => response(405, { detail: 'Method Not Allowed' }) });
    await expect(fetchLeavePreview(SERVER, 'o1')).resolves.toEqual({ kind: 'unsupported' });

    serve({
      '/organizations/o1/leave': () =>
        response(404, { detail: 'Not a member of this organization' }),
    });
    await expect(fetchLeavePreview(SERVER, 'o1')).rejects.toMatchObject({ status: 404 });
  });

  it('fails rather than showing a preview it cannot read', async () => {
    serve({
      '/organizations/o1/leave': () => response(200, { ...PREVIEW, belongings: { agents: 'x' } }),
    });
    await expect(fetchLeavePreview(SERVER, 'o1')).rejects.toThrow("Switch Console can't read");

    // Without the rooms the person started, the dialog would leave out what stays.
    const { rooms_kept: _kept, ...withoutRoomsKept } = PREVIEW.belongings;
    serve({
      '/organizations/o1/leave': () => response(200, { ...PREVIEW, belongings: withoutRoomsKept }),
    });
    await expect(fetchLeavePreview(SERVER, 'o1')).rejects.toThrow("Switch Console can't read");
  });

  it('confirms deleting what the account owns, keeps the session the server re-minted, and passes on its warning', async () => {
    extractAuthCookie.mockReturnValueOnce('switch_auth=re-minted');
    serve({
      '/organizations/o1/leave': () =>
        response(200, { ok: true, warning: 'Removed in WorkOS only.', deleted: null }),
    });
    const timeout = vi.spyOn(AbortSignal, 'timeout');

    await expect(leaveOrganization(SERVER, 'o1', true)).resolves.toEqual({
      warning: 'Removed in WorkOS only.',
    });

    const [url, init] = fetchMock.mock.calls.at(-1) as [string, RequestInit];
    expect(url).toMatch(/\/organizations\/o1\/leave\?delete_owned=true$/);
    expect(init.method).toBe('POST');
    expect(setSessionCookie).toHaveBeenCalledWith('srv-1', 'switch_auth=re-minted');
    // Leaving can tear a Cloud machine down: it waits as long as the dashboard does.
    expect(timeout).toHaveBeenCalledWith(120_000);
  });

  it('leaves the session as it was when the server re-minted none', async () => {
    serve({ '/organizations/o1/leave': () => response(200, { ok: true, warning: null }) });
    await expect(leaveOrganization(SERVER, 'o1', false)).resolves.toEqual({ warning: null });
    expect(setSessionCookie).not.toHaveBeenCalled();
  });

  it('raises the refusal to delete owned agents, and an unreachable directory, in the server’s words', async () => {
    serve({
      '/organizations/o1/leave': () =>
        response(409, {
          detail: {
            error: 'owns_agents',
            message: 'You own notes-bot. Confirm deleting it to leave.',
            owned: { agents: ['notes-bot'] },
          },
        }),
    });
    await expect(leaveOrganization(SERVER, 'o1', false)).rejects.toMatchObject({
      status: 409,
      code: 'owns_agents',
      detail: 'You own notes-bot. Confirm deleting it to leave.',
    });

    serve({
      '/organizations/o1/leave': () =>
        response(503, { detail: 'Switch couldn’t reach WorkOS. Nothing was changed.' }),
    });
    await expect(leaveOrganization(SERVER, 'o1', true)).rejects.toMatchObject({
      status: 503,
      detail: 'Switch couldn’t reach WorkOS. Nothing was changed.',
    });
  });
});

describe('creating an organization', () => {
  const WORKSPACE = { id: 't1', slug: 'acme', name: 'Acme', role: 'admin' };

  it('waits as long as the dashboard does for the directory to make it', async () => {
    const timeout = vi.spyOn(AbortSignal, 'timeout');
    serve({ '/organizations': () => response(201, { workspace: WORKSPACE }) });

    await expect(createOrganization(SERVER, 'Acme')).resolves.toMatchObject({ id: 't1' });

    expect(timeout).toHaveBeenCalledTimes(1);
    expect(timeout).toHaveBeenCalledWith(120_000);
  });

  const SIGN_IN_AGAIN = (organizationId: string | null) => () =>
    response(403, {
      detail: {
        error: 'directory_sign_in_required',
        message: 'Sign in again to set up your organization. Nothing was changed.',
        access_ended: false,
        organization_id: organizationId,
      },
    });

  it('raises a refusal that waits on signing in again as its own kind', async () => {
    serve({ '/organizations': SIGN_IN_AGAIN(null) });

    const refused = await createOrganization(SERVER, 'Acme').catch((cause: unknown) => cause);

    expect(refused).toBeInstanceOf(DirectorySignInRequiredError);
    expect(refused).toBeInstanceOf(GatewayError);
    expect(refused).toMatchObject({
      message: 'Sign in again to set up your organization. Nothing was changed.',
      status: 403,
      code: 'directory_sign_in_required',
      organizationId: null,
    });
    // A refusal, not a server from before organizations: nothing else is asked.
    expect(requestedPaths()).toEqual(['/organizations']);
    // What the renderer branches on.
    expect(serializeRpcError(refused)).toMatchObject({
      code: 'DirectorySignInRequiredError',
      data: { status: 403, code: 'directory_sign_in_required', organizationId: null },
    });
  });

  it('carries the organization the sign-in is to, when the server names one', async () => {
    serve({ '/organizations': SIGN_IN_AGAIN('org_01EXAMPLE') });

    await expect(createOrganization(SERVER, 'Acme')).rejects.toMatchObject({
      name: 'DirectorySignInRequiredError',
      organizationId: 'org_01EXAMPLE',
    });
  });

  it('leaves any other refusal as the server sent it', async () => {
    serve({
      '/organizations': () =>
        response(409, { detail: 'Accept the license first.', code: 'license_first' }),
    });

    const refused = await createOrganization(SERVER, 'Acme').catch((cause: unknown) => cause);

    expect(refused).not.toBeInstanceOf(DirectorySignInRequiredError);
    expect(refused).toMatchObject({ name: 'GatewayError', status: 409, code: 'license_first' });
  });

  it('leaves every other call on the usual wait', async () => {
    const timeout = vi.spyOn(AbortSignal, 'timeout');
    serve({ '/license': () => response(200, { version: 'v1', text: 'License' }) });

    await gatewayFetch(SERVER, '/license', { authenticated: false });

    expect(timeout).toHaveBeenCalledWith(30_000);
  });
});

describe('the organization a workspace invites people to', () => {
  const CURRENT = {
    id: 'org-1',
    slug: 'acme',
    name: 'Acme',
    role: 'org_admin',
    members_from_directory: true,
    directory_takes_changes: true,
    administers: true,
    can_manage_members: true,
  };

  it('is the directory’s, where it keeps the members', async () => {
    serve({ '/organizations/current': () => response(200, CURRENT) });

    await expect(fetchDirectoryOrganization(SERVER)).resolves.toEqual({
      id: 'org-1',
      name: 'Acme',
      administers: true,
      directoryTakesChanges: true,
    });
  });

  it('is none where the members are Switch’s own: the workspace’s links stand', async () => {
    serve({
      '/organizations/current': () =>
        response(200, {
          ...CURRENT,
          members_from_directory: false,
          directory_takes_changes: false,
        }),
    });

    await expect(fetchDirectoryOrganization(SERVER)).resolves.toBeNull();
  });

  it('is none for a workspace in no organization, and on a server older than the route', async () => {
    serve({ '/organizations/current': NOT_FOUND });

    await expect(fetchDirectoryOrganization(SERVER)).resolves.toBeNull();
  });

  it('refuses an answer it cannot read rather than guessing', async () => {
    serve({
      '/organizations/current': () => response(200, { ...CURRENT, administers: 'yes' }),
    });

    await expect(fetchDirectoryOrganization(SERVER)).rejects.toThrow(
      'S reported an unreadable administers: yes'
    );
  });
});

describe('inviting to an organization the directory keeps', () => {
  it('asks the server to have the directory e-mail the invitation', async () => {
    serve({
      '/organizations/current/invitations': () =>
        response(201, {
          id: 'invitation_01',
          email: 'ada@example.com',
          role: 'org_admin',
          state: 'pending',
          created_at: '2026-12-05T00:00:00Z',
          expires_at: '2026-12-12T00:00:00Z',
        }),
    });

    await expect(inviteToOrganization(SERVER, 'ada@example.com', 'org_admin')).resolves.toEqual({
      id: 'invitation_01',
      email: 'ada@example.com',
      role: 'org_admin',
      state: 'pending',
      createdAt: '2026-12-05T00:00:00Z',
      expiresAt: '2026-12-12T00:00:00Z',
    });
    const [, init] = fetchMock.mock.calls[0]!;
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ email: 'ada@example.com', role: 'org_admin' });
  });

  it('raises a wait on signing in again as its own kind, naming the organization', async () => {
    serve({
      '/organizations/current/invitations': () =>
        response(403, {
          detail: {
            error: 'directory_sign_in_required',
            message: 'Sign in again to invite people. Nothing was changed.',
            access_ended: false,
            organization_id: 'org_01EXAMPLE',
          },
        }),
    });

    await expect(inviteToOrganization(SERVER, 'ada@example.com', 'member')).rejects.toMatchObject({
      name: 'DirectorySignInRequiredError',
      message: 'Sign in again to invite people. Nothing was changed.',
      organizationId: 'org_01EXAMPLE',
    });
  });
});
