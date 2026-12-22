import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  generateSealingKeyPair,
  openProviderLogin,
  parseVertexLogin,
  sealingKeyFingerprint,
  sealingKeyId,
} from '@switch-console/agent-providers';
import {
  AUTHORIZED_USER_FIXTURE,
  SERVICE_ACCOUNT_KEY_FIXTURE,
} from '@switch-console/agent-providers/testing';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  fetchManagementControllers: vi.fn(),
  giveMachineLogin: vi.fn(),
  withdrawMachineLogin: vi.fn(),
  fetchMachineListedLogins: vi.fn(),
  fetchMachineOperation: vi.fn(),
  startMachineBrowserSignIn: vi.fn(),
  fetchMachineBrowserSignIn: vi.fn(),
  sendMachineSignInCode: vi.fn(),
  managementErrorMessage: vi.fn(),
  readLocalProviderSignIn: vi.fn(),
  pins: new Map<string, string>(),
  thisComputer: null as string | null,
  thisComputerKey: null as string | null,
  sshHosts: [] as { controllerId: string; sshHost: string }[],
  hostKey: vi.fn(),
}));

vi.mock('@main/core/agent-migration/agent-migration', () => ({ agentMigrationService: {} }));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn(), error: vi.fn(), info: vi.fn() } }));
vi.mock('@main/core/embedded-controller/embedded-controllers', () => ({
  embeddedControllerService: {
    enrolledControllerId: async () => mocks.thisComputer,
    sealingPublicKey: async () => mocks.thisComputerKey,
  },
}));
vi.mock('@main/core/host-controllers/host-controllers', () => ({
  hostControllerService: {
    recordsOn: async () => mocks.sshHosts,
    cleanupsOn: async () => [],
    record: async (sshHost: string) => ({ sshHost }),
    sealingPublicKey: (record: { sshHost: string }) => mocks.hostKey(record.sshHost),
  },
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
    run({ id: 'server-1', url: 'https://switch.example.com' }),
}));
vi.mock('@main/core/switch-servers/local-provider-sign-in', () => ({
  localProviderAuthPath: () => '/home/me/.codex/auth.json',
  readLocalProviderSignIn: mocks.readLocalProviderSignIn,
}));
vi.mock('@main/core/switch-servers/gateway-client', () => ({
  AgentManagementUnavailableError: class extends Error {},
  GatewayError: class extends Error {
    constructor(
      readonly kind: string,
      message: string,
      readonly status?: number,
      readonly detail?: string,
      readonly code?: string,
      readonly body?: string
    ) {
      super(message);
    }
  },
  deleteAgent: vi.fn(),
  deleteManagedAgent: vi.fn(),
  fetchAdvancedConfigSchema: vi.fn(),
  fetchManagedAgents: vi.fn(),
  managementErrorMessage: mocks.managementErrorMessage,
  managementErrorCode: vi.fn(() => null),
  setManagedAgentDesiredState: vi.fn(),
  updateManagedAgent: vi.fn(),
  fetchManagementControllers: mocks.fetchManagementControllers,
  giveMachineLogin: mocks.giveMachineLogin,
  withdrawMachineLogin: mocks.withdrawMachineLogin,
  fetchMachineListedLogins: mocks.fetchMachineListedLogins,
  fetchMachineOperation: mocks.fetchMachineOperation,
  startMachineBrowserSignIn: mocks.startMachineBrowserSignIn,
  fetchMachineBrowserSignIn: mocks.fetchMachineBrowserSignIn,
  sendMachineSignInCode: mocks.sendMachineSignInCode,
}));

const { managedAgentsController } = await import('./controller');
const { GatewayError } = await import('@main/core/switch-servers/gateway-client');

const keys = generateSealingKeyPair();
const FINGERPRINT = sealingKeyFingerprint(keys.publicKey);

function machine(sealingKey: { key: string; keyId: string } | null) {
  return { id: 'controller-1', name: 'build-box', sealingKey };
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.pins.clear();
  mocks.thisComputer = null;
  mocks.thisComputerKey = null;
  mocks.sshHosts = [];
  mocks.giveMachineLogin.mockResolvedValue({ operationId: 'op-1', revision: 1 });
});

describe('giving a machine a provider login', () => {
  it('seals it to the machine’s own key before it leaves this computer', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    ]);
    expect(
      await managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider: 'claude',
        login: { source: 'typed', kind: 'setup-token', credential: ' sk-ant-oat-given ' },
        fingerprint: FINGERPRINT,
      })
    ).toEqual({ operationId: 'op-1' });
    const [, controllerId, provider, sealed] = mocks.giveMachineLogin.mock.calls[0]!;
    expect([controllerId, provider]).toEqual(['controller-1', 'claude']);
    expect(JSON.stringify(sealed)).not.toContain('sk-ant');
    expect(
      openProviderLogin({ keys, controllerId: 'controller-1', provider: 'claude', sealed })
    ).toEqual({ kind: 'setup-token', credential: 'sk-ant-oat-given' });
  });

  it('seals a model provider key as the provider, the key and the model the CLI needs', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    ]);
    const give = (provider: string, model: string) =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider,
        login: {
          source: 'model-key',
          provider: 'openai',
          key: ' model-key-placeholder ',
          model,
          baseUrl: 'https://llm.example.test/v1',
          region: '',
          project: '',
        },
        fingerprint: FINGERPRINT,
      });
    await give('goose', 'gpt-5.6');
    const [, , provider, sealed] = mocks.giveMachineLogin.mock.calls[0]!;
    expect(provider).toBe('goose');
    const opened = openProviderLogin({ keys, controllerId: 'controller-1', provider, sealed });
    expect(opened.kind).toBe('model-key');
    expect(JSON.parse(opened.credential)).toEqual({
      v: 1,
      provider: 'openai',
      key: 'model-key-placeholder',
      model: 'gpt-5.6',
      baseUrl: 'https://llm.example.test/v1',
    });
    // Refused before anything is sent: Goose needs a model, and Junie takes no endpoint.
    await expect(give('goose', '')).rejects.toThrow(
      'Goose needs the model to use with the OpenAI key.'
    );
    await expect(give('junie', 'gpt-5.6')).rejects.toThrow(
      'Junie cannot be pointed at another OpenAI endpoint.'
    );
    expect(mocks.giveMachineLogin).toHaveBeenCalledOnce();
  });

  it('holds a model provider key on a Switch Cloud box to the model providers the box offers', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      { ...machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }), kind: 'ec2' },
      {
        ...machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
        id: 'controller-2',
      },
    ]);
    const give = (machineId: string, provider: string, key: Record<string, string>) =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId,
        provider,
        login: {
          source: 'model-key',
          key: 'model-key-placeholder',
          model: '',
          baseUrl: '',
          region: '',
          project: '',
          ...key,
        } as never,
        fingerprint: FINGERPRINT,
      });
    // Through the box's gateway: xAI and Groq for Pi, Bedrock for Junie.
    await give('controller-1', 'pi', { provider: 'xai' });
    await give('controller-1', 'pi', { provider: 'groq' });
    await give('controller-1', 'junie', { provider: 'amazon-bedrock', region: 'eu-central-1' });
    expect(mocks.giveMachineLogin).toHaveBeenCalledTimes(3);
    const [, , provider, sealed] = mocks.giveMachineLogin.mock.calls[0]!;
    expect(
      JSON.parse(
        openProviderLogin({ keys, controllerId: 'controller-1', provider, sealed }).credential
      )
    ).toMatchObject({ provider: 'xai' });
    // Not one the box doesn't offer the provider, nor an endpoint of one's own there.
    await expect(
      give('controller-1', 'cline', {
        provider: 'vertex',
        key: JSON.stringify(SERVICE_ACCOUNT_KEY_FIXTURE),
        project: 'example-project',
        region: 'europe-west1',
      })
    ).rejects.toThrow('cannot use a Vertex AI key');
    await expect(
      give('controller-1', 'pi', { provider: 'openai', baseUrl: 'https://llm.example.test/v1' })
    ).rejects.toThrow('cannot be pointed at another OpenAI endpoint');
    // A machine of one's own takes only what the CLI takes there.
    await expect(give('controller-2', 'junie', { provider: 'groq' })).rejects.toThrow(
      'cannot use a Groq key'
    );
    expect(mocks.giveMachineLogin).toHaveBeenCalledTimes(3);
  });

  it("sends this computer's own sign-in, for a provider that has one", async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    ]);
    mocks.readLocalProviderSignIn.mockResolvedValue('{"tokens":{}}');
    await managedAgentsController.giveMachineLogin({
      serverId: 'server-1',
      machineId: 'controller-1',
      provider: 'codex',
      login: { source: 'this-computer' },
      fingerprint: FINGERPRINT,
    });
    const [, , , sealed] = mocks.giveMachineLogin.mock.calls[0]!;
    expect(
      openProviderLogin({ keys, controllerId: 'controller-1', provider: 'codex', sealed })
    ).toEqual({ kind: 'auth-json', credential: '{"tokens":{}}' });
    await expect(
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider: 'claude',
        login: { source: 'this-computer' },
        fingerprint: FINGERPRINT,
      })
    ).rejects.toThrow(/cannot be given/);
  });

  it('says a Codex login in the OS keyring cannot be given', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    ]);
    mocks.readLocalProviderSignIn.mockResolvedValue(null);
    const give = (provider: 'codex' | 'opencode') =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider,
        login: { source: 'this-computer' },
        fingerprint: FINGERPRINT,
      });
    await expect(give('codex')).rejects.toThrow(
      /OS keyring, which cannot be given.*cli_auth_credentials_store = "file"/
    );
    await expect(give('opencode')).rejects.toThrow(
      'This computer is not signed in to opencode. Sign in here first.'
    );
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });

  describe('through Vertex AI', () => {
    let gcloud: string;
    const previous = process.env.CLOUDSDK_CONFIG;
    beforeEach(() => {
      gcloud = mkdtempSync(join(tmpdir(), 'gcloud-'));
      process.env.CLOUDSDK_CONFIG = gcloud;
      mocks.fetchManagementControllers.mockResolvedValue([
        machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
      ]);
    });
    afterEach(() => {
      if (previous === undefined) delete process.env.CLOUDSDK_CONFIG;
      else process.env.CLOUDSDK_CONFIG = previous;
      rmSync(gcloud, { recursive: true, force: true });
    });

    const give = (
      credentials: { from: 'key'; json: string } | { from: 'this-computer' },
      provider: 'claude' | 'codex' = 'claude',
      project = 'acme-ai'
    ) =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider,
        login: { source: 'vertex', project, region: 'global', credentials },
        fingerprint: FINGERPRINT,
      });

    function given() {
      const [, , provider, sealed] = mocks.giveMachineLogin.mock.calls.at(-1)!;
      const login = openProviderLogin({ keys, controllerId: 'controller-1', provider, sealed });
      expect(login.kind).toBe('vertex');
      return parseVertexLogin(login.credential);
    }

    it('seals a pasted service account key with the project and region', async () => {
      await give({ from: 'key', json: `  ${JSON.stringify(SERVICE_ACCOUNT_KEY_FIXTURE)}\n` });
      expect(JSON.stringify(mocks.giveMachineLogin.mock.calls[0]![3])).not.toContain('PRIVATE KEY');
      expect(given()).toEqual({
        v: 1,
        project: 'acme-ai',
        region: 'global',
        credentials: SERVICE_ACCOUNT_KEY_FIXTURE,
      });
    });

    it("seals this computer's Google sign-in, from CLOUDSDK_CONFIG", async () => {
      writeFileSync(
        join(gcloud, 'application_default_credentials.json'),
        JSON.stringify(AUTHORIZED_USER_FIXTURE)
      );
      await give({ from: 'this-computer' });
      expect(given().credentials).toEqual(AUTHORIZED_USER_FIXTURE);
    });

    it('says to sign in with gcloud when this computer has no Google sign-in', async () => {
      await expect(give({ from: 'this-computer' })).rejects.toThrow(
        'Run `gcloud auth application-default login` on this computer first.'
      );
      expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
    });

    it('refuses another provider, another credential type, or a bad project', async () => {
      const key = { from: 'key' as const, json: JSON.stringify(SERVICE_ACCOUNT_KEY_FIXTURE) };
      await expect(give(key, 'codex')).rejects.toThrow(/Only Claude/);
      await expect(
        give({ from: 'key', json: JSON.stringify({ type: 'external_account' }) })
      ).rejects.toThrow(/Only a service account key/);
      await expect(give({ from: 'key', json: '{' })).rejects.toThrow(/not JSON/);
      await expect(give({ from: 'key', json: ' ' })).rejects.toThrow(
        /Paste the service account key/
      );
      await expect(give(key, 'claude', 'Not A Project')).rejects.toThrow(/project id/);
      expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
    });
  });

  it('refuses a machine with no key, or a key that does not match its id', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([machine(null)]);
    const give = () =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider: 'claude',
        login: { source: 'typed', kind: 'api-key', credential: 'sk-ant-api-x' },
        fingerprint: FINGERPRINT,
      });
    await expect(give()).rejects.toThrow(/no key/);
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: 'ffffffffffffffff' }),
    ]);
    await expect(give()).rejects.toThrow(/does not match/);
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });

  describe('the key it is sealed to', () => {
    const attacker = generateSealingKeyPair();
    const keyed = (publicKey: string) =>
      machine({ key: publicKey, keyId: sealingKeyId(publicKey) });
    const give = (fingerprint = FINGERPRINT) =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider: 'claude',
        login: { source: 'typed', kind: 'api-key', credential: 'sk-ant-api-given' },
        fingerprint,
      });
    const shown = () =>
      managedAgentsController.machineSealingKey({
        serverId: 'server-1',
        machineId: 'controller-1',
      });
    const sealedTo = () => {
      const [, controllerId, provider, sealed] = mocks.giveMachineLogin.mock.calls.at(-1)!;
      return { controllerId, provider, sealed };
    };

    it('is pinned the first time a login is given, and held to after', async () => {
      mocks.fetchManagementControllers.mockResolvedValue([keyed(keys.publicKey)]);
      expect(await shown()).toEqual({ state: 'first-use', fingerprint: FINGERPRINT });

      await give();

      expect(mocks.pins.get('server-1|controller-1')).toBe(keys.publicKey);
      expect(await shown()).toEqual({
        state: 'verified',
        fingerprint: FINGERPRINT,
        source: 'pinned',
      });
      expect(openProviderLogin({ keys, ...sealedTo() })).toEqual({
        kind: 'api-key',
        credential: 'sk-ant-api-given',
      });
    });

    it('refuses a key the server swapped in for the pinned one, until the user trusts it', async () => {
      mocks.pins.set('server-1|controller-1', keys.publicKey);
      mocks.fetchManagementControllers.mockResolvedValue([keyed(attacker.publicKey)]);
      const swapped = sealingKeyFingerprint(attacker.publicKey);

      expect(await shown()).toEqual({
        state: 'changed',
        fingerprint: swapped,
        previousFingerprint: FINGERPRINT,
      });
      await expect(give(swapped)).rejects.toThrow(/another key for build-box/);
      expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
      expect(mocks.pins.get('server-1|controller-1')).toBe(keys.publicKey);

      await expect(
        managedAgentsController.trustMachineSealingKey({
          serverId: 'server-1',
          machineId: 'controller-1',
          fingerprint: FINGERPRINT,
        })
      ).rejects.toThrow(/yet another key/);
      await managedAgentsController.trustMachineSealingKey({
        serverId: 'server-1',
        machineId: 'controller-1',
        fingerprint: swapped,
      });
      await give(swapped);
      expect(openProviderLogin({ keys: attacker, ...sealedTo() }).credential).toBe(
        'sk-ant-api-given'
      );
    });

    it('refuses a key that changed after the user was shown one', async () => {
      mocks.fetchManagementControllers.mockResolvedValue([keyed(attacker.publicKey)]);
      await expect(give(FINGERPRINT)).rejects.toThrow(/changed while the login was being given/);
      expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
      expect(mocks.pins.size).toBe(0);
    });

    it("seals to this computer's own key, the one Console keeps for it, and refuses any other", async () => {
      mocks.thisComputer = 'controller-1';
      // Before its controller first started with one.
      mocks.fetchManagementControllers.mockResolvedValue([keyed(keys.publicKey)]);
      expect(await shown()).toMatchObject({ state: 'refused' });

      mocks.thisComputerKey = keys.publicKey;
      mocks.fetchManagementControllers.mockResolvedValue([keyed(attacker.publicKey)]);
      expect(await shown()).toMatchObject({ state: 'refused' });
      await expect(give(sealingKeyFingerprint(attacker.publicKey))).rejects.toThrow(
        /another key for build-box, this computer .* than its controller holds/
      );
      expect(mocks.giveMachineLogin).not.toHaveBeenCalled();

      mocks.fetchManagementControllers.mockResolvedValue([keyed(keys.publicKey)]);
      expect(await shown()).toEqual({
        state: 'verified',
        fingerprint: FINGERPRINT,
        source: 'machine',
      });
      await give();
      expect(mocks.giveMachineLogin).toHaveBeenCalledOnce();
      // Nothing to pin: Console holds the key itself.
      expect(mocks.pins.size).toBe(0);
    });

    it('reads an SSH host’s key on the host, and refuses another from the server', async () => {
      mocks.sshHosts = [{ controllerId: 'controller-1', sshHost: 'devbox' }];
      mocks.hostKey.mockResolvedValue({ kind: 'key', publicKey: keys.publicKey });
      mocks.pins.set('server-1|controller-1', attacker.publicKey);
      mocks.fetchManagementControllers.mockResolvedValue([keyed(attacker.publicKey)]);

      await expect(give(sealingKeyFingerprint(attacker.publicKey))).rejects.toThrow(
        /another key for build-box .* than the machine holds/
      );
      expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
      expect(mocks.hostKey).toHaveBeenCalledWith('devbox');

      mocks.fetchManagementControllers.mockResolvedValue([keyed(keys.publicKey)]);
      expect(await shown()).toEqual({
        state: 'verified',
        fingerprint: FINGERPRINT,
        source: 'machine',
      });
      await give();
      expect(mocks.pins.get('server-1|controller-1')).toBe(keys.publicKey);
      expect(openProviderLogin({ keys, ...sealedTo() }).credential).toBe('sk-ant-api-given');
    });

    it('holds an SSH host it cannot ask to the pinned key', async () => {
      mocks.sshHosts = [{ controllerId: 'controller-1', sshHost: 'devbox' }];
      mocks.hostKey.mockResolvedValue({ kind: 'unknown', reason: 'devbox is unreachable' });
      mocks.pins.set('server-1|controller-1', keys.publicKey);
      mocks.fetchManagementControllers.mockResolvedValue([keyed(attacker.publicKey)]);

      expect(await shown()).toMatchObject({ state: 'changed', previousFingerprint: FINGERPRINT });
      mocks.hostKey.mockResolvedValue({ kind: 'none' });
      expect(await shown()).toMatchObject({ state: 'refused' });
    });
  });

  it('says how the machine took the login up', async () => {
    const outcome = () =>
      managedAgentsController.machineLoginOutcome({
        serverId: 'server-1',
        machineId: 'controller-1',
        operationId: 'op-1',
      });
    mocks.fetchMachineOperation.mockResolvedValue({ state: 'claimed', error: null });
    expect(await outcome()).toEqual({ state: 'pending' });
    mocks.fetchMachineOperation.mockResolvedValue({ state: 'succeeded', error: null });
    expect(await outcome()).toEqual({ state: 'succeeded' });
    mocks.fetchMachineOperation.mockResolvedValue({
      state: 'failed',
      error: { code: 'provider_login_expired', message: 'It does not sign in.' },
    });
    expect(await outcome()).toEqual({
      state: 'failed',
      code: 'provider_login_expired',
      message: 'It does not sign in.',
    });
  });
});

describe('signing a machine in through a browser', () => {
  const PAGE = 'https://claude.ai/oauth/authorize?code=true';
  const read = () =>
    managedAgentsController.machineBrowserSignIn({
      serverId: 'server-1',
      machineId: 'controller-1',
      operationId: 'op-b',
    });

  it('starts it on the machine, with nothing sealed or sent from here', async () => {
    mocks.startMachineBrowserSignIn.mockResolvedValue({ operationId: 'op-b' });
    expect(
      await managedAgentsController.startMachineBrowserSignIn({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider: 'claude',
      })
    ).toEqual({ operationId: 'op-b' });
    expect(mocks.startMachineBrowserSignIn).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: 'server-1' }),
      'controller-1',
      'claude',
      {}
    );
    expect(mocks.fetchManagementControllers).not.toHaveBeenCalled();
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });

  it('starts a Kiro sign-in with the account the person chose', async () => {
    mocks.startMachineBrowserSignIn.mockResolvedValue({ operationId: 'op-k' });
    await managedAgentsController.startMachineBrowserSignIn({
      serverId: 'server-1',
      machineId: 'controller-1',
      provider: 'kiro',
      kiro: { via: 'github' },
    });
    expect(mocks.startMachineBrowserSignIn).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: 'server-1' }),
      'controller-1',
      'kiro',
      { kiro: { via: 'github' } }
    );
  });

  it("says why Switch refused to start it, in Switch's words", async () => {
    const body = JSON.stringify({
      error: { code: 'validation_error', message: 'This machine is still starting.' },
    });
    mocks.startMachineBrowserSignIn.mockRejectedValue(
      new GatewayError('http', 'Gateway request failed (409)', 409, undefined, undefined, body)
    );
    mocks.managementErrorMessage.mockReturnValue('This machine is still starting.');
    await expect(
      managedAgentsController.startMachineBrowserSignIn({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider: 'claude',
      })
    ).rejects.toThrow('This machine is still starting.');
  });

  it('reads the page to open, then how it ended', async () => {
    mocks.fetchMachineBrowserSignIn.mockResolvedValue(null);
    expect(await read()).toEqual({ state: 'starting' });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'pending',
      progress: null,
      result: null,
    });
    expect(await read()).toEqual({ state: 'starting' });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'claimed',
      progress: { sign_in: { url: PAGE, needs_code: true } },
      result: null,
    });
    expect(await read()).toEqual({ state: 'open', url: PAGE, userCode: null, needsCode: true });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'claimed',
      progress: { sign_in: { url: 'http://claude.ai/oauth', needs_code: true } },
      result: null,
    });
    expect(await read()).toEqual({ state: 'starting' });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'succeeded',
      progress: null,
      result: { outcome: 'succeeded' },
    });
    expect(await read()).toEqual({ state: 'succeeded' });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'failed',
      progress: null,
      result: { error: { code: 'login_rejected', message: 'Claude refused the code.' } },
    });
    expect(await read()).toEqual({ state: 'failed', message: 'Claude refused the code.' });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'expired',
      progress: null,
      result: null,
    });
    expect(await read()).toEqual({
      state: 'failed',
      message: 'The machine did not finish the sign-in in time. Start it again.',
    });
    mocks.fetchMachineBrowserSignIn.mockResolvedValue({
      state: 'cancelled',
      progress: null,
      result: null,
    });
    expect(await read()).toEqual({
      state: 'failed',
      message: 'A newer sign-in replaced this one.',
    });
  });

  it('sends the code the page showed', async () => {
    mocks.sendMachineSignInCode.mockResolvedValue(undefined);
    await managedAgentsController.sendMachineSignInCode({
      serverId: 'server-1',
      operationId: 'op-b',
      code: 'abc#def',
    });
    expect(mocks.sendMachineSignInCode).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: 'server-1' }),
      'op-b',
      'abc#def'
    );
  });
});

describe('whether this computer uses Claude through Vertex AI', () => {
  it("reads this computer's environment and Claude Code's settings", async () => {
    const config = mkdtempSync(join(tmpdir(), 'claude-config-'));
    try {
      vi.stubEnv('CLAUDE_CONFIG_DIR', config);
      vi.stubEnv('CLAUDE_CODE_USE_VERTEX', '');
      expect(await managedAgentsController.localClaudeUsesVertex()).toBe(false);
      writeFileSync(
        join(config, 'settings.json'),
        JSON.stringify({ env: { CLAUDE_CODE_USE_VERTEX: '1' } })
      );
      expect(await managedAgentsController.localClaudeUsesVertex()).toBe(true);
      rmSync(join(config, 'settings.json'));
      vi.stubEnv('CLAUDE_CODE_USE_VERTEX', 'true');
      expect(await managedAgentsController.localClaudeUsesVertex()).toBe(true);
    } finally {
      vi.unstubAllEnvs();
      rmSync(config, { recursive: true, force: true });
    }
  });
});

describe('a Switch Cloud box’s model logins', () => {
  const box = () => ({
    ...machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    kind: 'ec2',
  });
  const bedrockLogin = {
    source: 'model-key' as const,
    provider: 'amazon-bedrock' as const,
    key: 'bedrock-key-placeholder',
    model: 'eu.anthropic.claude-sonnet-5',
    baseUrl: '',
    region: 'eu-central-1',
    project: '',
  };

  it('seals one to the box’s key under its model provider’s box login id', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([box()]);
    expect(
      await managedAgentsController.giveBoxModelLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        login: {
          source: 'model-key',
          provider: 'amazon-bedrock',
          key: ' bedrock-key-placeholder ',
          model: 'eu.anthropic.claude-sonnet-5',
          baseUrl: '',
          region: 'eu-central-1',
          project: '',
        },
        fingerprint: FINGERPRINT,
      })
    ).toEqual({ operationId: 'op-1' });
    const [, controllerId, provider, sealed] = mocks.giveMachineLogin.mock.calls[0]!;
    expect([controllerId, provider]).toEqual(['controller-1', 'model:amazon-bedrock']);
    expect(JSON.stringify(sealed)).not.toContain('bedrock-key-placeholder');
    const opened = openProviderLogin({
      keys,
      controllerId: 'controller-1',
      provider: 'model:amazon-bedrock',
      sealed,
    });
    expect(opened.kind).toBe('model-key');
    expect(JSON.parse(opened.credential)).toEqual({
      v: 1,
      provider: 'amazon-bedrock',
      key: 'bedrock-key-placeholder',
      model: 'eu.anthropic.claude-sonnet-5',
      region: 'eu-central-1',
    });
  });

  it('refuses one for a machine that is not a Switch Cloud box, or no model provider', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    ]);
    const give = (login: typeof bedrockLogin) =>
      managedAgentsController.giveBoxModelLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        login,
        fingerprint: FINGERPRINT,
      });
    await expect(give(bedrockLogin)).rejects.toThrow(/build-box is not a Switch Cloud box/);
    mocks.fetchManagementControllers.mockResolvedValue([box()]);
    await expect(
      give({ ...bedrockLogin, provider: 'claude' as unknown as 'amazon-bedrock' })
    ).rejects.toThrow(/'claude' is not a model provider/);
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });

  it('refuses one without the model every provider starts on, or with an endpoint', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([box()]);
    const give = (login: typeof bedrockLogin) =>
      managedAgentsController.giveBoxModelLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        login,
        fingerprint: FINGERPRINT,
      });
    await expect(give({ ...bedrockLogin, model: '' })).rejects.toThrow(/needs the model/);
    await expect(
      give({
        ...bedrockLogin,
        provider: 'openai' as unknown as 'amazon-bedrock',
        region: '',
        baseUrl: 'https://proxy.example/v1',
      })
    ).rejects.toThrow(/cannot be pointed at another OpenAI endpoint/);
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });

  it('refuses one the box could not use before anything leaves this computer', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([box()]);
    await expect(
      managedAgentsController.giveBoxModelLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        login: {
          source: 'model-key',
          provider: 'amazon-bedrock',
          key: 'bedrock-key-placeholder',
          model: '',
          baseUrl: '',
          region: '',
          project: '',
        },
        fingerprint: FINGERPRINT,
      })
    ).rejects.toThrow(/AWS region/);
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });

  it('lists the box’s logins and removes one by its model provider', async () => {
    mocks.fetchMachineListedLogins.mockResolvedValue([
      { provider: 'model:anthropic', revision: 1, updatedAt: null },
    ]);
    expect(
      await managedAgentsController.machineListedLogins({
        serverId: 'server-1',
        machineId: 'controller-1',
      })
    ).toEqual([{ provider: 'model:anthropic', revision: 1, updatedAt: null }]);
    await managedAgentsController.removeBoxModelLogin({
      serverId: 'server-1',
      machineId: 'controller-1',
      modelProvider: 'anthropic',
    });
    expect(mocks.withdrawMachineLogin).toHaveBeenCalledWith(
      expect.anything(),
      'controller-1',
      'model:anthropic'
    );
  });
});

describe('giving Claude Code an Amazon Bedrock API key', () => {
  it('seals a `bedrock` login only for a provider that takes one', async () => {
    mocks.fetchManagementControllers.mockResolvedValue([
      machine({ key: keys.publicKey, keyId: sealingKeyId(keys.publicKey) }),
    ]);
    const give = (provider: string) =>
      managedAgentsController.giveMachineLogin({
        serverId: 'server-1',
        machineId: 'controller-1',
        provider,
        login: {
          source: 'bedrock',
          key: 'bedrock-key-placeholder',
          region: 'eu-central-1',
          model: '',
        },
        fingerprint: FINGERPRINT,
      });
    await expect(give('codex')).rejects.toThrow(/does not sign in with an Amazon Bedrock API key/);
    expect(mocks.giveMachineLogin).not.toHaveBeenCalled();
  });
});
