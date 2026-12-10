import {
  generateSealingKeyPair,
  openAgentSecret,
  sealingKeyFingerprint,
  sealingKeyId,
} from '@switch-console/agent-providers';
import type { GiveAgentSecretInput } from '@switch-console/chat-ui/contracts/agent-secrets';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  fetchManagementControllers: vi.fn(),
  fetchAgentSecrets: vi.fn(),
  createAgentSecret: vi.fn(),
  putAgentSecretGrant: vi.fn(),
  declineAgentSecretRequest: vi.fn(),
  pins: new Map<string, string>(),
}));

vi.mock('@main/core/agent-migration/agent-migration', () => ({ agentMigrationService: {} }));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn(), error: vi.fn(), info: vi.fn() } }));
vi.mock('@main/core/embedded-controller/embedded-controllers', () => ({
  embeddedControllerService: { enrolledControllerId: async () => null },
}));
vi.mock('@main/core/host-controllers/host-controllers', () => ({
  hostControllerService: { recordsOn: async () => [] },
}));
vi.mock('./sealing-key-pins', () => ({
  sealingKeyPins: {
    get: async (serverId: string, controllerId: string) => {
      const key = mocks.pins.get(`${serverId}|${controllerId}`);
      return key === undefined ? null : { key, pinnedAt: '2026-11-16T00:00:00.000Z' };
    },
    set: async (serverId: string, controllerId: string, key: string) => {
      mocks.pins.set(`${serverId}|${controllerId}`, key);
    },
  },
}));
vi.mock('@main/core/workspaces/workspaces-store', () => ({ requireWorkspaceForServer: vi.fn() }));
vi.mock('@main/core/workspaces/workspace-session', () => ({
  withReachableServerWorkspaceSession: (_serverId: string, run: (server: unknown) => unknown) =>
    run({ id: 'server-1', name: 'Example', url: 'https://switch.example.com' }),
}));
vi.mock('@main/core/switch-servers/gateway-client', () => ({
  AgentManagementUnavailableError: class extends Error {},
  GatewayError: class extends Error {},
  fetchManagementControllers: mocks.fetchManagementControllers,
  fetchAgentSecrets: mocks.fetchAgentSecrets,
  createAgentSecret: mocks.createAgentSecret,
  putAgentSecretGrant: mocks.putAgentSecretGrant,
  declineAgentSecretRequest: mocks.declineAgentSecretRequest,
}));

const { CANNOT_DELIVER_SECRETS, managedAgentsController } = await import('./controller');

const VALUE = 'example-secret-value-1234';
const keys = generateSealingKeyPair();
const FINGERPRINT = sealingKeyFingerprint(keys.publicKey);
// As Switch writes it, not as `toISOString` would: the scope must carry Switch's string.
const STORED_EXPIRY = '2026-12-31T00:00:00+00:00';

function keyed(publicKey: string) {
  return {
    id: 'controller-1',
    name: 'build-box',
    sealingKey: { key: publicKey, keyId: sealingKeyId(publicKey) },
    deliversSecrets: true,
  };
}

function secret(extra: Partial<{ id: string; name: string; expires_at: string | null }> = {}) {
  return {
    id: 'secret-1',
    name: 'EXAMPLE_API_KEY',
    note: '',
    expires_at: null,
    grants: [],
    ...extra,
  };
}

function input(extra: Partial<GiveAgentSecretInput> = {}): GiveAgentSecretInput {
  return {
    name: 'EXAMPLE_API_KEY',
    value: VALUE,
    note: 'for the example API',
    expiresAt: '2026-12-31T00:00:00.000Z',
    delivery: 'env',
    sessionMaxSeconds: 3600,
    hidden: null,
    ...extra,
  };
}

const give = (secretInput: GiveAgentSecretInput, fingerprint = FINGERPRINT) =>
  managedAgentsController.giveAgentSecret({
    serverId: 'server-1',
    agentId: 'agent-1',
    machineId: 'controller-1',
    fingerprint,
    secret: secretInput,
  });

beforeEach(() => {
  vi.clearAllMocks();
  mocks.pins.clear();
  mocks.fetchManagementControllers.mockResolvedValue([keyed(keys.publicKey)]);
  mocks.fetchAgentSecrets.mockResolvedValue([]);
  mocks.createAgentSecret.mockResolvedValue(secret({ expires_at: STORED_EXPIRY }));
  mocks.putAgentSecretGrant.mockResolvedValue({});
});

describe('answering what an agent asked for', () => {
  it('says the agent was not told when Switch could not tell it of a grant', async () => {
    mocks.putAgentSecretGrant.mockResolvedValue({
      grant: {},
      answered_request: { request_id: 'request-1', agent_told: false },
    });
    expect(await give(input())).toEqual({ agentTold: false });
  });

  it('says no request was answered by a grant that answered none', async () => {
    expect(await give(input())).toEqual({ agentTold: null });
  });

  it('says the agent was not told when Switch could not tell it of a decline', async () => {
    mocks.declineAgentSecretRequest.mockResolvedValue({ agent_told: false });
    expect(
      await managedAgentsController.declineAgentSecretRequest({
        serverId: 'server-1',
        requestId: 'request-1',
      })
    ).toEqual({ agentTold: false });
    expect(mocks.declineAgentSecretRequest).toHaveBeenCalledWith(expect.anything(), 'request-1');
  });
});

describe('giving an agent a secret', () => {
  it('creates it, then seals it to the machine for a scope carrying the expiry Switch stored', async () => {
    await give(input());

    expect(mocks.createAgentSecret).toHaveBeenCalledWith(expect.anything(), {
      name: 'EXAMPLE_API_KEY',
      note: 'for the example API',
      expires_at: '2026-12-31T00:00:00.000Z',
    });
    const [, secretId, agentId, grant] = mocks.putAgentSecretGrant.mock.calls[0]!;
    expect([secretId, agentId, grant.delivery]).toEqual(['secret-1', 'agent-1', 'env']);
    expect(grant.scope).toEqual({
      controllerId: 'controller-1',
      agentId: 'agent-1',
      secretId: 'secret-1',
      name: 'EXAMPLE_API_KEY',
      delivery: 'env',
      expiresAt: STORED_EXPIRY,
      sessionMaxSeconds: 3600,
    });
    expect(JSON.stringify(grant)).not.toContain(VALUE);
    expect(
      openAgentSecret({
        keys,
        expected: { controllerId: 'controller-1', agentId: 'agent-1' },
        scope: grant.scope,
        sealed: grant.sealed,
        now: new Date('2026-12-01T00:00:00Z'),
      })
    ).toBe(VALUE);
    expect(mocks.pins.get('server-1|controller-1')).toBe(keys.publicKey);
  });

  it('reuses a secret the owner already has by name, with its own expiry', async () => {
    mocks.fetchAgentSecrets.mockResolvedValue([secret({ id: 'secret-9', expires_at: null })]);
    await give(input({ expiresAt: null }));
    expect(mocks.createAgentSecret).not.toHaveBeenCalled();
    const [, secretId, , grant] = mocks.putAgentSecretGrant.mock.calls[0]!;
    expect(secretId).toBe('secret-9');
    expect(grant.scope).toMatchObject({ secretId: 'secret-9', expiresAt: null });
  });

  it('seals a hidden secret for its server’s full address and header', async () => {
    await give(
      input({
        delivery: 'hidden',
        hidden: {
          url: ' https://MCP.example.com/mcp ',
          headerName: 'Authorization',
          headerTemplate: 'Bearer {EXAMPLE_API_KEY}',
        },
      })
    );
    const [, , , grant] = mocks.putAgentSecretGrant.mock.calls[0]!;
    expect(grant.scope).toMatchObject({
      delivery: 'hidden',
      url: 'https://mcp.example.com/mcp',
      headerName: 'Authorization',
      headerTemplate: 'Bearer {EXAMPLE_API_KEY}',
    });
  });

  it('refuses a reserved name or a bad address before creating anything', async () => {
    await expect(give(input({ name: 'SWITCH_API_TOKEN' }))).rejects.toThrow(/reserved/);
    await expect(
      give(
        input({
          delivery: 'hidden',
          hidden: {
            url: 'http://mcp.example.com/mcp',
            headerName: 'Authorization',
            headerTemplate: 'Bearer {EXAMPLE_API_KEY}',
          },
        })
      )
    ).rejects.toThrow();
    expect(mocks.createAgentSecret).not.toHaveBeenCalled();
    expect(mocks.putAgentSecretGrant).not.toHaveBeenCalled();
  });

  it('refuses a key the server swapped in for the pinned one', async () => {
    const attacker = generateSealingKeyPair();
    mocks.pins.set('server-1|controller-1', keys.publicKey);
    mocks.fetchManagementControllers.mockResolvedValue([keyed(attacker.publicKey)]);
    await expect(give(input(), sealingKeyFingerprint(attacker.publicKey))).rejects.toThrow(
      /another key for build-box/
    );
    expect(mocks.createAgentSecret).not.toHaveBeenCalled();
    expect(mocks.putAgentSecretGrant).not.toHaveBeenCalled();
  });

  it('refuses a machine whose controller does not report delivering secrets', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      { ...keyed(keys.publicKey), deliversSecrets: false },
    ]);
    expect(
      await managedAgentsController.secretSealingKey({
        serverId: 'server-1',
        machineId: 'controller-1',
      })
    ).toEqual({ state: 'refused', reason: CANNOT_DELIVER_SECRETS });
    await expect(give(input())).rejects.toThrow('This machine cannot deliver secrets yet');
    expect(mocks.createAgentSecret).not.toHaveBeenCalled();
    expect(mocks.putAgentSecretGrant).not.toHaveBeenCalled();
  });

  it('refuses a key other than the one the owner was shown', async () => {
    await expect(give(input(), 'not the shown one')).rejects.toThrow(/changed while/);
    expect(mocks.putAgentSecretGrant).not.toHaveBeenCalled();
    expect(mocks.pins.size).toBe(0);
  });

  it('keeps the value out of every error', async () => {
    mocks.putAgentSecretGrant.mockRejectedValue(new Error('Switch refused the grant.'));
    const failures = await Promise.all(
      [
        input(),
        input({ name: 'PATH' }),
        input({ sessionMaxSeconds: 0 }),
        input({
          delivery: 'hidden',
          hidden: { url: 'not a url', headerName: 'X', headerTemplate: 'x' },
        }),
      ].map((given) => give(given).catch((error: unknown) => error))
    );
    for (const failure of failures) {
      expect(failure).toBeInstanceOf(Error);
      expect(String((failure as Error).message)).not.toContain(VALUE);
      expect(String((failure as Error).stack)).not.toContain(VALUE);
    }
  });
});
