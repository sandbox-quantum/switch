import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const getSessionCookie = vi.hoisted(() => vi.fn());
const refreshSession = vi.hoisted(() => vi.fn());
const reauthenticateManagedServer = vi.hoisted(() => vi.fn());

const managedServerHostBlocked = vi.hoisted(() => vi.fn(() => null));
const managedServerStoppedPhase = vi.hoisted(() => vi.fn(() => null));
const noteManagedServerUnanswered = vi.hoisted(() => vi.fn());

vi.mock('@main/core/managed-switch-server/managed-server-status', () => ({
  managedServerHostBlocked,
  managedServerStoppedPhase,
  noteManagedServerUnanswered,
}));

vi.mock('./servers-store', () => ({ getSessionCookie }));
vi.mock('./auth', () => ({ refreshSession, reauthenticateManagedServer }));
vi.mock('./console-identity', () => ({ consoleIdentityHeaders: async () => ({}) }));

const {
  fetchDecisionSettingsFromServer,
  fetchDefaultRoutingFromServer,
  testDecisionSettingsOnServer,
  updateDecisionSettingsOnServer,
  updateDefaultRoutingOnServer,
} = await import('./decision-settings');
const { fetchRoomDetail, setRoomRouting, setRoomTriageAgent } = await import('./gateway-client');

const SERVER = {
  id: 'srv-1',
  name: 'S',
  url: 'https://switch.example.com',
  dashboardUrl: null,
  managed: false,
} as never;

/** A far-from-expiry JWT, so no renewal path is exercised here. */
function validJwt(): string {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url');
  const exp = Math.floor(Date.now() / 1000) + 24 * 60 * 60;
  const payload = Buffer.from(JSON.stringify({ sub: 'u1', exp })).toString('base64url');
  return `${header}.${payload}.sig`;
}

function response(status: number, body: unknown): Response {
  const text = body === null ? '' : typeof body === 'string' ? body : JSON.stringify(body);
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => (typeof body === 'string' || body === null ? {} : body),
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => text,
  } as unknown as Response;
}

/** As a self-hosted server answers: the server's model, an own endpoint allowed. */
const SETTINGS_JSON = {
  backend: 'server_default',
  endpoint: null,
  has_key: false,
  threshold: null,
  endpoint_allowed: true,
  server_default: { label: 'Qwen3 235B (Bedrock)', model: 'qwen3-235b' },
};

const SETTINGS = {
  backend: 'server_default',
  endpoint: null,
  hasKey: false,
  threshold: null,
  endpointAllowed: true,
  serverDefault: { label: 'Qwen3 235B (Bedrock)', model: 'qwen3-235b' },
};

const ENDPOINT_INPUT = {
  backend: 'endpoint' as const,
  endpoint: 'https://decide.example',
  threshold: 0.5,
};

const fetchMock = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal('fetch', fetchMock);
  getSessionCookie.mockResolvedValue(validJwt());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('fetchDecisionSettingsFromServer', () => {
  it('returns the loaded settings on success, never a key', async () => {
    fetchMock.mockResolvedValue(response(200, SETTINGS_JSON));

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toEqual({
      kind: 'loaded',
      settings: SETTINGS,
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/decision-settings');
    expect(init.method ?? 'GET').toBe('GET');
  });

  it('reads Switch Cloud’s answer, where no own endpoint is allowed', async () => {
    fetchMock.mockResolvedValue(response(200, { ...SETTINGS_JSON, endpoint_allowed: false }));

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toMatchObject({
      kind: 'loaded',
      settings: { endpointAllowed: false, backend: 'server_default' },
    });
  });

  it('reads a model choice the server no longer offers as the server default', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        source: 'workspace',
        workspace: { backend: 'gemini', endpoint: null, threshold: null, has_api_key: false },
        server_default: { configured: true, info: { label: 'Qwen3 235B (Bedrock)', model: 'q' } },
      })
    );

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toMatchObject({
      kind: 'loaded',
      settings: { backend: 'server_default', serverDefault: { label: 'Qwen3 235B (Bedrock)' } },
    });
  });

  it('maps a rejected session onto unauthenticated so the caller prompts a sign-in', async () => {
    fetchMock.mockResolvedValue(response(401, 'Token expired'));

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toEqual({
      kind: 'unauthenticated',
    });
  });

  it('reports a member who is not a workspace admin as forbidden, not a thrown error', async () => {
    fetchMock.mockResolvedValue(response(403, { detail: 'Workspace admin access required' }));

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toEqual({ kind: 'forbidden' });
  });

  it('reports a server without the route as unsupported', async () => {
    fetchMock.mockResolvedValue(response(404, { detail: 'Not Found' }));

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toEqual({
      kind: 'unsupported',
    });
  });

  it('reports an unreachable gateway rather than failing silently', async () => {
    fetchMock.mockRejectedValue(new Error('ECONNREFUSED'));

    await expect(fetchDecisionSettingsFromServer(SERVER)).resolves.toMatchObject({
      kind: 'error',
    });
  });

  it('rethrows a server fault rather than flattening it into a form error', async () => {
    fetchMock.mockResolvedValue(response(500, 'Internal Server Error'));

    await expect(fetchDecisionSettingsFromServer(SERVER)).rejects.toMatchObject({ status: 500 });
  });
});

describe('updateDecisionSettingsOnServer', () => {
  it('returns the saved settings on success', async () => {
    fetchMock.mockResolvedValue(response(200, SETTINGS_JSON));

    await expect(
      updateDecisionSettingsOnServer(SERVER, { backend: 'server_default' })
    ).resolves.toEqual({ kind: 'saved', settings: SETTINGS });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ backend: 'server_default' });
  });

  it('PUTs an own endpoint, omitting api_key when none is given so the stored one is kept', async () => {
    fetchMock.mockResolvedValue(response(200, SETTINGS_JSON));

    await updateDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/decision-settings');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({
      backend: 'endpoint',
      endpoint: 'https://decide.example',
      threshold: 0.5,
    });
  });

  it('sends a new key, or the request to clear the stored one', async () => {
    fetchMock.mockResolvedValue(response(200, SETTINGS_JSON));

    await updateDecisionSettingsOnServer(SERVER, { ...ENDPOINT_INPUT, apiKey: 'placeholder' });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toMatchObject({ api_key: 'placeholder' });

    await updateDecisionSettingsOnServer(SERVER, { ...ENDPOINT_INPUT, clearApiKey: true });
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toMatchObject({ clear_api_key: true });
  });

  it('reports an own endpoint refused on Switch Cloud with its code', async () => {
    fetchMock.mockResolvedValue(
      response(422, {
        detail: { code: 'endpoint_not_allowed', message: 'Switch Cloud uses its own model.' },
      })
    );

    await expect(updateDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT)).resolves.toEqual({
      kind: 'refused',
      refusal: { code: 'endpoint_not_allowed', message: 'Switch Cloud uses its own model.' },
    });
  });

  it('reports a model choice refused with its code, in the server’s other shape', async () => {
    fetchMock.mockResolvedValue(
      response(422, {
        detail: 'The decision model is chosen by the server.',
        code: 'backend_not_offered',
      })
    );

    await expect(
      updateDecisionSettingsOnServer(SERVER, { backend: 'server_default' })
    ).resolves.toEqual({
      kind: 'refused',
      refusal: {
        code: 'backend_not_offered',
        message: 'The decision model is chosen by the server.',
      },
    });
  });

  it('words a FastAPI validation list as its messages rather than raw JSON', async () => {
    fetchMock.mockResolvedValue(
      response(422, {
        detail: [{ loc: ['body', 'threshold'], msg: 'Input should be less than or equal to 1' }],
      })
    );

    await expect(updateDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT)).resolves.toEqual({
      kind: 'refused',
      refusal: { code: null, message: 'Input should be less than or equal to 1' },
    });
  });

  it('reports a member who is not a workspace admin as forbidden', async () => {
    fetchMock.mockResolvedValue(response(403, { detail: 'Workspace admin access required' }));

    await expect(updateDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT)).resolves.toEqual({
      kind: 'forbidden',
    });
  });

  it('rethrows a server fault rather than flattening it into a form error', async () => {
    fetchMock.mockResolvedValue(response(500, 'Internal Server Error'));

    await expect(updateDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT)).rejects.toMatchObject({
      status: 500,
    });
  });
});

describe('testDecisionSettingsOnServer', () => {
  it('POSTs the endpoint as entered and returns the pick, confidence and latency', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        ok: true,
        agent: 'deploy-bot',
        model_choice: 'deploy-bot',
        confidence: 0.91,
        latency_ms: 420,
        backend: 'endpoint',
        error: null,
      })
    );

    await expect(testDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT)).resolves.toEqual({
      kind: 'tested',
      outcome: {
        ok: true,
        agent: 'deploy-bot',
        modelChoice: 'deploy-bot',
        confidence: 0.91,
        latencyMs: 420,
        backend: 'endpoint',
        error: null,
      },
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/decision-settings/test');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({
      backend: 'endpoint',
      endpoint: 'https://decide.example',
      threshold: 0.5,
    });
  });

  it('tests the server’s model as `default`, sending nothing of the workspace’s', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        ok: true,
        agent: null,
        model_choice: 'none',
        confidence: 0.2,
        latency_ms: 300,
        backend: 'default',
        error: null,
      })
    );

    await testDecisionSettingsOnServer(SERVER, { backend: 'default' });

    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ backend: 'default' });
  });

  it('returns a failed decision as an answer, with its reason', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        ok: false,
        agent: null,
        model_choice: null,
        confidence: null,
        latency_ms: null,
        backend: 'endpoint',
        error: { code: 'unreachable', message: 'The endpoint did not answer.' },
      })
    );

    await expect(testDecisionSettingsOnServer(SERVER, ENDPOINT_INPUT)).resolves.toMatchObject({
      kind: 'tested',
      outcome: {
        ok: false,
        error: { code: 'unreachable', message: 'The endpoint did not answer.' },
      },
    });
  });

  it('reports refused values as invalid', async () => {
    fetchMock.mockResolvedValue(response(422, { detail: 'endpoint must be an http(s) URL' }));

    await expect(
      testDecisionSettingsOnServer(SERVER, { ...ENDPOINT_INPUT, endpoint: 'nope' })
    ).resolves.toEqual({ kind: 'invalid', message: 'endpoint must be an http(s) URL' });
  });
});

describe('the workspace’s default routing', () => {
  it('reads the default, null meaning the server’s', async () => {
    fetchMock.mockResolvedValue(response(200, { mode: null }));

    await expect(fetchDefaultRoutingFromServer(SERVER)).resolves.toEqual({
      kind: 'loaded',
      routing: { mode: null, serverDefault: null },
    });
    expect(fetchMock.mock.calls[0][0]).toBe(
      'https://switch.example.com/gateway/decision-settings/default-routing'
    );
  });

  it('reports a server that predates it as unsupported', async () => {
    fetchMock.mockResolvedValue(response(404, { detail: 'Not Found' }));

    await expect(fetchDefaultRoutingFromServer(SERVER)).resolves.toEqual({ kind: 'unsupported' });
  });

  it('PUTs a new default and returns what the server stored', async () => {
    fetchMock.mockResolvedValue(response(200, { mode: 'follow_ups' }));

    await expect(updateDefaultRoutingOnServer(SERVER, 'follow_ups')).resolves.toEqual({
      kind: 'saved',
      routing: { mode: 'follow_ups', serverDefault: null },
    });
    const [, init] = fetchMock.mock.calls[0];
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({ mode: 'follow_ups' });

    await updateDefaultRoutingOnServer(SERVER, null);
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ mode: null });
  });

  it('reports a member who is not a workspace admin as forbidden', async () => {
    fetchMock.mockResolvedValue(response(403, { detail: 'Workspace admin access required' }));

    await expect(updateDefaultRoutingOnServer(SERVER, 'auto_route')).resolves.toEqual({
      kind: 'forbidden',
    });
  });
});

describe('a room’s routing', () => {
  const ROOM_JSON = {
    id: 'room-1',
    name: 'ops',
    description: '',
    channel_type: null,
    agent_count: 2,
    bridge_display_name: null,
    archived: false,
    created_at: '2026-10-27T10:00:00Z',
  };

  it('reads routing from the room detail, with whether Auto-route can act', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        ...ROOM_JSON,
        auto_route: {
          on: true,
          available: false,
          reason: 'Auto-route needs a decision service.',
          fallback_agent: 'agent-7',
          fallback_agent_name: 'triage-bot',
        },
        routing: {
          mode: 'auto_route',
          agent: null,
          source: 'workspace_default',
          fallback_agent: { id: 'agent-7', name: 'triage-bot' },
        },
      })
    );

    const room = await fetchRoomDetail(SERVER, 'room-1');
    expect(room.routing).toEqual({
      mode: 'auto_route',
      agent: null,
      source: 'workspace_default',
      fallbackAgent: { id: 'agent-7', name: 'triage-bot' },
      autoRouteAvailable: false,
      autoRouteReason: 'Auto-route needs a decision service.',
    });
  });

  it('leaves it absent for a server that predates it', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        ...ROOM_JSON,
        auto_route: { on: true, available: true, reason: null, fallback_agent: null },
      })
    );

    const room = await fetchRoomDetail(SERVER, 'room-1');
    expect(room.routing).toBeUndefined();
  });

  it('PUTs a mode, One agent by its agent’s name, and returns the routing as it now stands', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        mode: 'one_agent',
        agent: { id: 'agent-3', name: 'helper' },
        source: 'own',
        fallback_agent: null,
      })
    );

    await expect(
      setRoomRouting(SERVER, 'room-1', { mode: 'one_agent', agent: 'helper' })
    ).resolves.toEqual({
      mode: 'one_agent',
      agent: { id: 'agent-3', name: 'helper' },
      source: 'own',
      fallbackAgent: null,
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/rooms/room-1/routing');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({ mode: 'one_agent', agent: 'helper' });
  });

  it('returns a room to the workspace default', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        mode: 'follow_ups',
        agent: null,
        source: 'workspace_default',
        fallback_agent: null,
      })
    );

    await setRoomRouting(SERVER, 'room-1', { mode: 'default', agent: null });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ mode: 'default', agent: null });
  });

  it('names the triage agent through the auto-route route, touching nothing else', async () => {
    fetchMock.mockResolvedValue(
      response(200, {
        on: true,
        available: true,
        reason: null,
        fallback_agent: 'agent-7',
        fallback_agent_name: 'triage-bot',
      })
    );

    await expect(setRoomTriageAgent(SERVER, 'room-1', 'agent-7')).resolves.toEqual({
      fallbackAgent: { id: 'agent-7', name: 'triage-bot' },
      autoRouteAvailable: true,
      autoRouteReason: null,
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/rooms/room-1/auto-route');
    expect(JSON.parse(init.body)).toEqual({ fallback_agent: 'agent-7' });
  });
});
