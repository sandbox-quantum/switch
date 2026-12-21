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

const { restartBridgeOnServer, setZulipAgentBotsOwnerOnServer, updateBridgeOnServer } =
  await import('./update-bridge');

const SERVER = {
  id: 'srv-1',
  name: 'S',
  url: 'https://switch.example.com',
  managed: false,
} as never;

const PARAMS = {
  bridgeId: 'bridge-1',
  channelCreationEnabled: false,
};

/** A far-from-expiry JWT, so no renewal path is exercised here. */
function validJwt(): string {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url');
  const exp = Math.floor(Date.now() / 1000) + 24 * 60 * 60;
  const payload = Buffer.from(JSON.stringify({ sub: 'u1', exp })).toString('base64url');
  return `${header}.${payload}.sig`;
}

function response(status: number, body: unknown): Response {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => (typeof body === 'string' ? {} : body),
    headers: { get: () => null, getSetCookie: () => [] },
    text: async () => text,
  } as unknown as Response;
}

const UPDATED = {
  bridge_id: 'bridge-1',
  bridge_type: 'slack',
  display_name: 'Acme Slack',
  status: 'active',
  is_default: false,
  channel_creation_supported: true,
  channel_creation_enabled: false,
};

const fetchMock = vi.fn();

describe('updateBridgeOnServer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(validJwt());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('returns the updated bridge on success', async () => {
    fetchMock.mockResolvedValue(response(200, UPDATED));

    await expect(updateBridgeOnServer(SERVER, PARAMS)).resolves.toEqual({
      kind: 'updated',
      bridge: {
        id: 'bridge-1',
        type: 'slack',
        displayName: 'Acme Slack',
        status: 'active',
        isDefault: false,
        preconfigured: null,
        homeUrl: null,
        channelCreationSupported: true,
        canCreateChannels: false,
        channelCreationBlocker: null,
        directorySearchSupported: true,
        directorySearchHint: 'Your name or handle',
        attention: null,
        attentionAction: null,
        agentBotsOwner: null,
        teamPlacementSupported: false,
        channelIdsRefused: null,
        privateChannels: null,
        privateChannelNeedsLinkedAccount: false,
        publicChannelAddsCreator: false,
        receivesWebhooks: false,
        webhookUrl: null,
        commands: {},
        keepsRoomsOnDelete: false,
      },
    });
  });

  it('PATCHes the bridge by id with only the changed field', async () => {
    fetchMock.mockResolvedValue(response(200, UPDATED));

    await updateBridgeOnServer(SERVER, PARAMS);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/bridge-1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body)).toEqual({ channel_creation_enabled: false });
  });

  it('maps a rejected session onto unauthenticated so the caller prompts a sign-in', async () => {
    fetchMock.mockResolvedValue(response(401, 'Token expired'));

    await expect(updateBridgeOnServer(SERVER, PARAMS)).resolves.toEqual({
      kind: 'unauthenticated',
    });
  });

  it('reports a non-admin as forbidden, not as a bad form entry', async () => {
    // Editing a bridge is admin-only, same as registering one.
    fetchMock.mockResolvedValue(response(403, { detail: 'Admin access required' }));

    await expect(updateBridgeOnServer(SERVER, PARAMS)).resolves.toEqual({ kind: 'forbidden' });
  });

  it("reports a platform's own refusal to create channels as invalid, not forbidden", async () => {
    // Turning channel creation on for a connection whose platform cannot do
    // it at all returns 400 with a message naming the platform — a rejected
    // argument, not an admin-only failure.
    fetchMock.mockResolvedValue(
      response(400, {
        detail:
          'telegram cannot create channels from Switch, so this connection cannot be allowed ' +
          'to. Create the chat on the platform and add the bot to it; Switch adopts it as a room.',
      })
    );

    await expect(
      updateBridgeOnServer(SERVER, { ...PARAMS, channelCreationEnabled: true })
    ).resolves.toEqual({
      kind: 'invalid',
      message:
        'telegram cannot create channels from Switch, so this connection cannot be allowed ' +
        'to. Create the chat on the platform and add the bot to it; Switch adopts it as a room.',
    });
  });

  it('reports a rejected default-team choice as invalid, with the server’s own sentence', async () => {
    // Setting a default team that Switch is not in, or that does not exist,
    // comes back 422 from the PATCH.
    fetchMock.mockResolvedValue(
      response(422, {
        detail: 'Switch is not in that team. Add it to the team first, then make it the default.',
      })
    );

    await expect(
      updateBridgeOnServer(SERVER, { ...PARAMS, connectionConfig: { team_id: 't2' } })
    ).resolves.toEqual({
      kind: 'invalid',
      message: 'Switch is not in that team. Add it to the team first, then make it the default.',
    });
  });

  it('reports a stopped bridge’s refusal to check a default-team change, not a thrown error', async () => {
    fetchMock.mockResolvedValue(
      response(503, {
        detail:
          'The connection is not running, so Switch cannot check this change with the platform; try again in a moment.',
      })
    );

    await expect(
      updateBridgeOnServer(SERVER, { ...PARAMS, connectionConfig: { team_id: 't2' } })
    ).resolves.toEqual({
      kind: 'error',
      message:
        'The connection is not running, so Switch cannot check this change with the platform; try again in a moment.',
    });
  });

  it('reports Microsoft Graph’s own refusal of a default-team change, not a thrown error', async () => {
    fetchMock.mockResolvedValue(
      response(502, { detail: 'Microsoft could not be asked whether Switch is in team t2' })
    );

    await expect(
      updateBridgeOnServer(SERVER, { ...PARAMS, connectionConfig: { team_id: 't2' } })
    ).resolves.toEqual({
      kind: 'error',
      message: 'Microsoft could not be asked whether Switch is in team t2',
    });
  });

  it('surfaces an unreachable gateway rather than failing silently', async () => {
    fetchMock.mockRejectedValue(new Error('ECONNREFUSED'));

    await expect(updateBridgeOnServer(SERVER, PARAMS)).resolves.toMatchObject({ kind: 'error' });
  });

  it('rethrows a server fault rather than flattening it into a form error', async () => {
    fetchMock.mockResolvedValue(response(500, 'Internal Server Error'));

    await expect(updateBridgeOnServer(SERVER, PARAMS)).rejects.toMatchObject({ status: 500 });
  });
});

describe('restartBridgeOnServer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(validJwt());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('POSTs to the bridge’s restart route and returns the bridge', async () => {
    fetchMock.mockResolvedValue(response(200, UPDATED));

    const result = await restartBridgeOnServer(SERVER, 'bridge-1');

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/bridge-1/restart');
    expect(init.method).toBe('POST');
    expect(result).toMatchObject({ kind: 'updated', bridge: { id: 'bridge-1' } });
  });

  it('reports a bridge that cannot start again as invalid, with the server’s reason', async () => {
    fetchMock.mockResolvedValue(response(422, { detail: 'The bot token was revoked.' }));

    await expect(restartBridgeOnServer(SERVER, 'bridge-1')).resolves.toEqual({
      kind: 'invalid',
      message: 'The bot token was revoked.',
    });
  });

  it('reports a non-admin as forbidden', async () => {
    fetchMock.mockResolvedValue(response(403, { detail: 'Admin access required' }));

    await expect(restartBridgeOnServer(SERVER, 'bridge-1')).resolves.toEqual({
      kind: 'forbidden',
    });
  });
});

describe('setZulipAgentBotsOwnerOnServer', () => {
  /** Not a real key. */
  const OWNER_KEY = 'not-a-real-owner-key';
  const ZULIP = { ...UPDATED, bridge_type: 'zulip', display_name: 'Example Zulip' };

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
    getSessionCookie.mockResolvedValue(validJwt());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("PATCHes the owner's email and key together into the connection's config", async () => {
    fetchMock.mockResolvedValue(response(200, ZULIP));

    await expect(
      setZulipAgentBotsOwnerOnServer(SERVER, 'bridge-1', {
        email: 'grace@zulip.example.com',
        apiKey: OWNER_KEY,
      })
    ).resolves.toMatchObject({ kind: 'updated', bridge: { displayName: 'Example Zulip' } });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/collaborations/bridge-1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body)).toEqual({
      connection_config: { owner_email: 'grace@zulip.example.com', owner_api_key: OWNER_KEY },
    });
  });

  it('re-keys the same owner by sending the email again with the new key', async () => {
    fetchMock.mockResolvedValue(response(200, ZULIP));

    await setZulipAgentBotsOwnerOnServer(SERVER, 'bridge-1', {
      email: 'grace@zulip.example.com',
      apiKey: 'not-a-real-new-key',
    });

    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      connection_config: {
        owner_email: 'grace@zulip.example.com',
        owner_api_key: 'not-a-real-new-key',
      },
    });
  });

  it('turns agent bots off by clearing both fields', async () => {
    fetchMock.mockResolvedValue(response(200, ZULIP));

    await setZulipAgentBotsOwnerOnServer(SERVER, 'bridge-1', null);

    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      connection_config: { owner_email: null, owner_api_key: null },
    });
  });

  it("waits as long as the same check at setup, so Zulip's slowness gets the server's sentence", async () => {
    const timeoutSpy = vi.spyOn(AbortSignal, 'timeout');
    try {
      fetchMock.mockResolvedValue(response(200, ZULIP));
      await setZulipAgentBotsOwnerOnServer(SERVER, 'bridge-1', null);
      expect(timeoutSpy.mock.calls).toEqual([[120_000]]);
    } finally {
      timeoutSpy.mockRestore();
    }
  });

  it("passes on the server's refusal of the account as its own sentence, without the key", async () => {
    const refusal =
      "Grace Hopper doesn't own the Switch bot and isn't an organization admin. Use the zuliprc of the person who owns the Switch bot, or of an organization admin.";
    fetchMock.mockResolvedValue(response(400, { detail: refusal }));

    const result = await setZulipAgentBotsOwnerOnServer(SERVER, 'bridge-1', {
      email: 'grace@zulip.example.com',
      apiKey: OWNER_KEY,
    });

    expect(result).toEqual({ kind: 'invalid', message: refusal });
    expect(JSON.stringify(result)).not.toContain(OWNER_KEY);
  });

  it('reports a non-admin as forbidden', async () => {
    fetchMock.mockResolvedValue(response(403, { detail: 'Admin access required' }));

    await expect(setZulipAgentBotsOwnerOnServer(SERVER, 'bridge-1', null)).resolves.toEqual({
      kind: 'forbidden',
    });
  });
});
