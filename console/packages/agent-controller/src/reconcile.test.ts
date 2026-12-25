import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  allowInPolicy,
  type DevicePolicy,
  disallowInPolicy,
  emptyDevicePolicy,
  pieceOf,
  pieceSize,
  type SkillIndex,
  type SkillPiece,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { LaunchOutcomeUnknown } from './errors';
import { silentLogger } from './log';
import { BOX_PROVIDERS } from './providers';
import {
  definitionProblem,
  planReconcile,
  reconcile,
  type ReconcileDeps,
  NEWER_CONFIG_DETAIL,
  NEWER_CONFIG_DETAIL_CLOUD,
  UNOBSERVABLE_DETAIL,
  CONFIG_TOO_LARGE_RETRY_MS,
  configTooLargeDetail,
} from './reconcile';
import { emptyObservation } from './runtime';
import { type AgentAssignment, type Assignment, PROVIDERS } from './schemas';
import type { GivenLogin } from './sealed-logins';
import { localPieceStore, SkillDelivery } from './skill-delivery';
import { LAUNCH_GRACE_MS, mapAgentProcess } from './status';
import { ControllerStore } from './store';
import { FakeRuntime, type RuntimeCall } from './testing/fake-runtime';

const RELAY = 'http://127.0.0.1:43210';

function agent(overrides: Partial<AgentAssignment> = {}, definition = {}): AgentAssignment {
  return {
    agent_id: 'agent-1',
    revision: 1,
    desired_state: 'running',
    ...overrides,
    definition: {
      name: 'scout',
      display_name: null,
      icon_url: null,
      provider: 'claude',
      model: null,
      advanced_config: {},
      instructions: '',
      auto_approve: false,
      auto_mode: false,
      directory: null,
      isolation: 'shared',
      ...definition,
    },
  };
}

function assignment(...agents: AgentAssignment[]): Assignment {
  return { revision: agents.reduce((sum, entry) => sum + entry.revision, 0), agents };
}

let dir: string;
let store: ControllerStore;
let runtime: FakeRuntime;
let minted: string[];
let forgotten: string[];
/** The relay's endpoint as the credentials are checked against it. */
let endpoint: string;
let clock: number;
let missingProvider: boolean;
let givenLogin: GivenLogin | null;
let policy: DevicePolicy | null;

function deps(): ReconcileDeps {
  return {
    store,
    runtime,
    context: () => ({ dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy }),
    ensureCredentials: async (agentId) => {
      if (runtime.credentials.get(agentId)?.endpoint === endpoint) return false;
      minted.push(agentId);
      await runtime.writeCredentials(agentId, {
        endpoint,
        token: `swlr_${minted.length}`,
        hub: `${endpoint.replace('http', 'ws')}/hub`,
        providerLogin: null,
      });
      return true;
    },
    givenLogin: async () => givenLogin,
    forgetAgent: (agentId) => void forgotten.push(agentId),
    binaryPath: async (provider) => (missingProvider ? null : `/usr/bin/${provider}`),
    now: () => clock,
    log: silentLogger,
  };
}

beforeEach(() => {
  givenLogin = null;
  policy = emptyDevicePolicy();
  dir = mkdtempSync(join(tmpdir(), 'controller-reconcile-'));
  store = ControllerStore.open(join(dir, 'controller.db'));
  runtime = new FakeRuntime();
  minted = [];
  forgotten = [];
  endpoint = RELAY;
  clock = Date.parse('2026-01-01T00:00:00Z');
  missingProvider = false;
});

afterEach(() => {
  store.close();
  rmSync(dir, { recursive: true, force: true });
});

describe('reconcile', () => {
  it('starts a running agent: points it at the relay, launches its watcher', async () => {
    await reconcile(assignment(agent()), deps());
    expect(minted).toEqual(['agent-1']);
    expect(runtime.credentials.get('agent-1')).toEqual({
      endpoint: RELAY,
      token: 'swlr_1',
      hub: `${RELAY.replace('http', 'ws')}/hub`,
      providerLogin: null,
    });
    const [launch] = runtime.launches();
    expect(launch!.options).toEqual({
      isolation: 'shared',
      restart: false,
      replaceIdentity: false,
      clearTakenOver: true,
    });
    expect(launch!.template.start.input.cwd).toBe('/data/workspaces/scout');
    expect(launch!.template.execution!.credentialsPath).toBe(
      '/data/agents/agent-1/credentials.json'
    );
    expect(launch!.template.execution!.binaryPath).toBe('/usr/bin/claude');
    expect(store.agent('agent-1')).toMatchObject({ appliedRevision: 1, failure: null });
    expect(store.restartsSince('agent-1', 0)).toBe(0);
  });

  it('gives an agent the login given to the machine, in a process of its own', async () => {
    givenLogin = {
      status: 'connected',
      provider: 'claude',
      revision: '2',
      kind: 'setup-token',
      credential: 'sk-ant-oat-given',
    };
    await reconcile(assignment(agent()), deps());
    const [launch] = runtime.launches();
    expect(launch!.options.isolation).toBe('isolated');
    expect(launch!.template.start.input.env).toMatchObject({
      CLAUDE_CODE_OAUTH_TOKEN: 'sk-ant-oat-given',
    });
  });

  it("gives an agent a key given from Console's key form in the variables its CLI reads", async () => {
    givenLogin = {
      status: 'connected',
      provider: 'droid',
      revision: '3',
      kind: 'api-key',
      credential: 'factory-key-placeholder',
    };
    await reconcile(assignment(agent({}, { provider: 'droid' })), deps());
    expect(runtime.launches()[0]!.template.start.input.env).toMatchObject({
      FACTORY_API_KEY: 'factory-key-placeholder',
    });
  });

  it('gives an agent a model provider key as its provider, model and key', async () => {
    givenLogin = {
      status: 'connected',
      provider: 'goose',
      revision: '4',
      kind: 'model-key',
      credential: JSON.stringify({
        v: 1,
        provider: 'amazon-bedrock',
        key: 'bedrock-key-placeholder',
        model: 'eu.anthropic.claude-sonnet-5',
        region: 'eu-central-1',
      }),
    };
    await reconcile(assignment(agent({}, { provider: 'goose' })), deps());
    const [launch] = runtime.launches();
    expect(launch!.options.isolation).toBe('isolated');
    expect(launch!.template.start.input.env).toMatchObject({
      GOOSE_PROVIDER: 'aws_bedrock',
      GOOSE_MODEL: 'eu.anthropic.claude-sonnet-5',
      GOOSE_DISABLE_KEYRING: '1',
      AWS_BEARER_TOKEN_BEDROCK: 'bedrock-key-placeholder',
      AWS_REGION: 'eu-central-1',
    });
  });

  it('gives each Qwen Code agent a memory folder of its own, under its state root', async () => {
    await reconcile(
      assignment(
        agent({ agent_id: 'agent-1' }, { provider: 'qwen', name: 'one' }),
        agent({ agent_id: 'agent-2' }, { provider: 'qwen', name: 'two' })
      ),
      deps()
    );
    const memory = runtime
      .launches()
      .map((launch) => launch.template.start.input.env.QWEN_CODE_MEMORY_BASE_DIR);
    expect(memory).toEqual([
      '/data/watchers/agent-1/provider-memory',
      '/data/watchers/agent-2/provider-memory',
    ]);
  });

  it('gives an agent on a provider that keeps nothing once per machine no such folder', async () => {
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()[0]!.template.start.input.env).toEqual({});
  });

  it('does nothing more once the revision is applied and running', async () => {
    await reconcile(assignment(agent()), deps());
    runtime.calls.length = 0;
    const actions = await reconcile(assignment(agent()), deps());
    expect(actions).toEqual([]);
    expect(runtime.calls).toEqual([]);
  });

  it('hands a revision bump to the running agent host without restarting it, keeping its relay token', async () => {
    await reconcile(assignment(agent()), deps());
    await reconcile(assignment(agent({ revision: 2 }, { model: 'opus' })), deps());
    const launches = runtime.launches();
    expect(launches).toHaveLength(2);
    expect(launches[1]!.options).toMatchObject({
      restart: false,
      replaceIdentity: false,
    });
    expect(launches[1]!.template.start.input.model).toEqual({ id: 'opus' });
    expect(minted).toEqual(['agent-1']);
    expect(store.agent('agent-1')?.appliedRevision).toBe(2);
    expect(store.restartsSince('agent-1', 0)).toBe(0);
  });

  it('replaces the saved identity when the provider or directory changes', async () => {
    policy = allowInPolicy(policy!, 'agent-1', { bypass: false, directory: '/srv/repo' });
    await reconcile(assignment(agent()), deps());
    await reconcile(assignment(agent({ revision: 2 }, { provider: 'codex' })), deps());
    await reconcile(
      assignment(agent({ revision: 3 }, { provider: 'codex', directory: '/srv/repo' })),
      deps()
    );
    const launches = runtime.launches();
    expect(launches[1]!.options).toMatchObject({ restart: true, replaceIdentity: true });
    expect(launches[2]!.options).toMatchObject({ restart: true, replaceIdentity: true });
    expect(launches[2]!.template.start.input.cwd).toBe('/srv/repo');
  });

  it('stops an agent whose desired state is stopped, and records the revision', async () => {
    await reconcile(assignment(agent()), deps());
    await reconcile(assignment(agent({ revision: 2, desired_state: 'stopped' })), deps());
    expect(runtime.calls.at(-1)).toEqual({ kind: 'stop', agentId: 'agent-1', wait: false });
    expect(store.agent('agent-1')?.appliedRevision).toBe(2);
    runtime.calls.length = 0;
    await reconcile(assignment(agent({ revision: 2, desired_state: 'stopped' })), deps());
    expect(runtime.calls).toEqual([]);
  });

  it('records a stopped agent that never ran without touching its watcher', async () => {
    await reconcile(assignment(agent({ desired_state: 'stopped' })), deps());
    expect(runtime.calls).toEqual([]);
    expect(store.agent('agent-1')?.appliedRevision).toBe(1);
  });

  it('stops a removed agent, deletes its relay token and forgets it', async () => {
    await reconcile(assignment(agent()), deps());
    store.saveCursor('agent-1', 12, '2026-01-01T00:00:00Z');
    await reconcile({ revision: 9, agents: [] }, deps());
    expect(runtime.calls.slice(-2)).toEqual([
      { kind: 'stop', agentId: 'agent-1', wait: false },
      { kind: 'deleteCredentials', agentId: 'agent-1' },
    ]);
    expect(runtime.credentials.has('agent-1')).toBe(false);
    expect(forgotten).toEqual(['agent-1']);
    expect(store.agent('agent-1')).toBeNull();
    expect(store.cursors().has('agent-1')).toBe(false);
  });

  it('starts again a watcher that is gone without a failure, as after a reboot', async () => {
    await reconcile(assignment(agent()), deps());
    runtime.kill('agent-1', null);
    clock += LAUNCH_GRACE_MS;
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(2);
    expect(runtime.launches()[1]!.options).toMatchObject({ restart: false, clearTakenOver: false });
    expect(store.restartsSince('agent-1', 0)).toBe(1);
  });

  it('leaves a failed watcher down until something asks for it', async () => {
    await reconcile(assignment(agent()), deps());
    runtime.kill('agent-1', 'Shared SDK host exited with code 1.');
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(1);
  });

  it('leaves a watcher that was taken over standing down', async () => {
    await reconcile(assignment(agent()), deps());
    runtime.kill('agent-1', null);
    runtime.observation('agent-1').takenOver = {
      at: '2026-01-01T00:00:00Z',
      reason: 'another client',
      connectionId: 'c',
    };
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(1);
  });

  it('does not launch again a watcher still coming up after its launch', async () => {
    await reconcile(assignment(agent()), deps());
    // Launched, but not yet showing as alive: its owner records are not written yet.
    runtime.kill('agent-1', null);
    clock += 500;
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(1);
    clock += LAUNCH_GRACE_MS;
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(2);
  });

  it('restarts a running watcher whose relay credentials had to be rewritten', async () => {
    await reconcile(assignment(agent()), deps());
    runtime.calls.length = 0;
    endpoint = 'http://127.0.0.1:50000';
    await reconcile(assignment(agent()), deps());
    expect(runtime.credentials.get('agent-1')?.endpoint).toBe('http://127.0.0.1:50000');
    expect(runtime.launches()).toHaveLength(1);
    expect(runtime.launches()[0]!.options).toMatchObject({ restart: true, clearTakenOver: false });
    expect(store.restartsSince('agent-1', 0)).toBe(1);
  });

  it('relaunches a watcher that failed on its relay token only once it has a new one', async () => {
    await reconcile(assignment(agent()), deps());
    const refused =
      'Shared SDK watcher was evicted: Switch rejected the agent credentials (HTTP 401)';
    runtime.kill('agent-1', refused);
    clock += LAUNCH_GRACE_MS;
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(1);
    endpoint = 'http://127.0.0.1:50000';
    await reconcile(assignment(agent()), deps());
    expect(runtime.launches()).toHaveLength(2);
  });

  it('refuses to apply a revision older than the one applied', async () => {
    await reconcile(assignment(agent({ revision: 5 })), deps());
    const actions = await reconcile(assignment(agent({ revision: 4 })), deps());
    expect(actions).toEqual([expect.objectContaining({ kind: 'hold' })]);
    expect(runtime.launches()).toHaveLength(1);
  });

  it('records an unknown provider as an invalid definition, once', async () => {
    await reconcile(assignment(agent({}, { provider: 'gemini' })), deps());
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'definition_invalid',
      revision: 1,
    });
    expect(runtime.calls).toEqual([]);
    expect(await reconcile(assignment(agent({}, { provider: 'gemini' })), deps())).toEqual([]);
  });

  it('records an advanced configuration field it does not know as invalid, naming it', async () => {
    const entry = agent({}, { advanced_config: { effort: 'high', sandbox: 'workspace-write' } });
    await reconcile(assignment(entry), deps());
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'definition_invalid',
      detail: expect.stringContaining("'sandbox'"),
    });
    expect(runtime.calls).toEqual([]);
  });

  it('records an advanced configuration value a session cannot start with as invalid', async () => {
    await reconcile(assignment(agent({}, { advanced_config: { maxTurns: 2.5 } })), deps());
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'definition_invalid',
      detail: expect.stringContaining('maxTurns'),
    });
    expect(runtime.calls).toEqual([]);
  });

  it('records an agent id that cannot be a directory name as invalid', async () => {
    await reconcile(assignment(agent({ agent_id: '../escape' })), deps());
    expect(store.agent('../escape')?.failure?.reason).toBe('definition_invalid');
    await reconcile({ revision: 2, agents: [] }, deps());
    expect(store.agent('../escape')).toBeNull();
    expect(runtime.calls).toEqual([]);
  });

  it('records a directory in the controller’s data directory as invalid, and never starts it', async () => {
    const directories = [
      join(dir, 'data'),
      join(dir, 'data', 'secrets'),
      join(dir, 'data', 'workspaces', '..', 'agents', 'agent-1'),
    ];
    await reconcile(
      assignment(
        ...directories.map((directory, index) =>
          agent({ agent_id: `agent-${index}` }, { name: `scout-${index}`, directory })
        )
      ),
      deps()
    );
    for (const index of directories.keys())
      expect(store.agent(`agent-${index}`)?.failure).toMatchObject({
        reason: 'definition_invalid',
        detail: expect.stringContaining('data directory'),
      });
    expect(runtime.calls).toEqual([]);
  });

  it('records a relative directory as invalid, and never starts it', async () => {
    const directories = [
      'relative',
      'relative/dir',
      '.',
      '..',
      '../../../.local/state/switch/agent-controller',
    ];
    await reconcile(
      assignment(
        ...directories.map((directory, index) =>
          agent({ agent_id: `agent-${index}` }, { name: `scout-${index}`, directory })
        )
      ),
      deps()
    );
    for (const [index, directory] of directories.entries())
      expect(store.agent(`agent-${index}`)?.failure).toMatchObject({
        reason: 'definition_invalid',
        detail: `The working directory '${directory}' is not an absolute path.`,
      });
    expect(runtime.calls).toEqual([]);
  });

  it('starts an agent the server gave a directory in the data directory’s old workspaces folder', async () => {
    const directory = join(dir, 'data', 'workspaces', 'scout');
    await reconcile(assignment(agent({}, { directory })), deps());
    expect(store.agent('agent-1')).toMatchObject({ appliedRevision: 1, failure: null });
  });

  it('runs an agent asking for bypass with approvals until the device allows it, and again once it no longer does', async () => {
    const modes = () =>
      runtime.calls.flatMap((call) =>
        call.kind === 'launch' ? [call.template.start.input.runtimeMode] : []
      );
    const entry = agent({}, { auto_approve: true });
    await reconcile(assignment(entry), deps());
    expect(modes()).toEqual(['approval-required']);
    expect(store.agent('agent-1')).toMatchObject({ appliedRevision: 1, failure: null });

    await reconcile(assignment(entry), deps());
    expect(modes()).toEqual(['approval-required']);

    policy = allowInPolicy(policy!, 'agent-1', { bypass: true, directory: null });
    await reconcile(assignment(entry), deps());
    expect(modes()).toEqual(['approval-required', 'full-access']);

    policy = disallowInPolicy(policy, 'agent-1', { bypass: true, directory: null });
    await reconcile(assignment(entry), deps());
    expect(modes()).toEqual(['approval-required', 'full-access', 'approval-required']);
  });

  it.each(['bypassPermissions', 'dontAsk'])(
    'runs a Claude agent whose advanced configuration sets permissionMode %s without it until the device allows bypass, and again once it no longer does',
    async (mode) => {
      const launched = () =>
        runtime.calls.flatMap((call) =>
          call.kind === 'launch'
            ? [
                {
                  runtimeMode: call.template.start.input.runtimeMode,
                  permissionMode: call.template.start.input.agentDefinition?.permissionMode,
                },
              ]
            : []
        );
      const entry = agent({}, { advanced_config: { permissionMode: mode, maxTurns: 5 } });
      await reconcile(assignment(entry), deps());
      expect(launched()).toEqual([{ runtimeMode: 'approval-required', permissionMode: undefined }]);
      expect(runtime.launches('agent-1')[0]!.template.start.input.agentDefinition?.maxTurns).toBe(
        5
      );

      await reconcile(assignment(entry), deps());
      expect(launched()).toHaveLength(1);

      policy = allowInPolicy(policy!, 'agent-1', { bypass: true, directory: null });
      await reconcile(assignment(entry), deps());
      expect(launched().at(-1)).toEqual({ runtimeMode: 'approval-required', permissionMode: mode });
      expect(runtime.launches('agent-1').at(-1)!.options.restart).toBe(false);

      await reconcile(assignment(entry), deps());
      expect(launched()).toHaveLength(2);

      policy = disallowInPolicy(policy, 'agent-1', { bypass: true, directory: null });
      await reconcile(assignment(entry), deps());
      expect(launched().at(-1)).toEqual({
        runtimeMode: 'approval-required',
        permissionMode: undefined,
      });
      expect(launched()).toHaveLength(3);
    }
  );

  it('keeps a permissionMode that asks as it is, and every permissionMode where agents run as users of their own', async () => {
    await reconcile(assignment(agent({}, { advanced_config: { permissionMode: 'plan' } })), deps());
    expect(runtime.launches('agent-1')[0]!.template.start.input.agentDefinition).toMatchObject({
      permissionMode: 'plan',
    });

    policy = null;
    await reconcile(
      assignment(
        agent(
          { agent_id: 'agent-2' },
          { name: 'other', advanced_config: { permissionMode: 'bypassPermissions' } }
        )
      ),
      deps()
    );
    expect(runtime.launches('agent-2')[0]!.template.start.input.agentDefinition).toMatchObject({
      permissionMode: 'bypassPermissions',
    });
  });

  it('refuses a directory outside the workspaces folder until the device allows it, and stops it once it no longer does', async () => {
    const entry = agent({}, { directory: '/srv/repos/app' });
    await reconcile(assignment(entry), deps());
    // Its own reason, so Switch can say it waits for its owner rather than that it failed.
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'not_allowed_on_device',
      detail: expect.stringContaining('this device has not allowed that'),
    });
    expect(runtime.launches('agent-1')).toHaveLength(0);

    policy = allowInPolicy(policy!, 'agent-1', { bypass: false, directory: '/srv/repos' });
    await reconcile(assignment(entry), deps());
    expect(runtime.launches('agent-1')).toHaveLength(1);
    expect(runtime.launches('agent-1')[0]!.template.start.input.cwd).toBe('/srv/repos/app');

    policy = disallowInPolicy(policy, 'agent-1', 'all');
    await reconcile(assignment(entry), deps());
    expect(runtime.calls.at(-1)).toEqual({ kind: 'stop', agentId: 'agent-1', wait: false });
    expect(store.agent('agent-1')?.failure?.reason).toBe('not_allowed_on_device');
  });

  it('never lets the device policy open the data directory', async () => {
    policy = allowInPolicy(policy!, 'agent-1', { bypass: false, directory: dir });
    await reconcile(assignment(agent({}, { directory: join(dir, 'data', 'secrets') })), deps());
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'definition_invalid',
      detail: expect.stringContaining('data directory'),
    });
    expect(runtime.launches('agent-1')).toHaveLength(0);
  });

  it('applies bypass and directories as defined where agents run as users of their own', async () => {
    policy = null;
    await reconcile(
      assignment(agent({}, { auto_approve: true, directory: '/var/lib/agents/agent/repo' })),
      deps()
    );
    const [launch] = runtime.launches('agent-1');
    expect(launch!.template.start.input.runtimeMode).toBe('full-access');
    expect(launch!.template.start.input.cwd).toBe('/var/lib/agents/agent/repo');
  });

  it('leaves a live host alone while local-app discovery is absent, then restarts once it publishes new endpoints', async () => {
    let current:
      | {
          mcpServers: Record<
            string,
            { transport: 'http'; url: string; headers: Record<string, string> }
          >;
          connectorMcpServers: string[];
        }
      | undefined = {
      mcpServers: {
        switch_unreal: { transport: 'http', url: 'http://127.0.0.1:10001/mcp', headers: {} },
      },
      connectorMcpServers: [],
    };
    const localAppMcp = async () => current;
    await reconcile(assignment(agent()), { ...deps(), localAppMcp });
    expect(runtime.launches('agent-1')).toHaveLength(1);

    // Discovery file removed during Console startup/shutdown: do not bounce to empty servers.
    current = undefined;
    await reconcile(assignment(agent()), { ...deps(), localAppMcp });
    expect(runtime.launches('agent-1')).toHaveLength(1);

    // Fresh discovery published on a new port: restart once with the new endpoint.
    current = {
      mcpServers: {
        switch_unreal: { transport: 'http', url: 'http://127.0.0.1:10002/mcp', headers: {} },
      },
      connectorMcpServers: [],
    };
    await reconcile(assignment(agent()), { ...deps(), localAppMcp });
    expect(runtime.launches('agent-1')).toHaveLength(2);
    expect(runtime.launches('agent-1')[1]!.template.start.input.mcpServers).toEqual(
      current.mcpServers
    );
  });

  it('records a missing provider CLI, and retries on the next pass', async () => {
    missingProvider = true;
    await reconcile(assignment(agent()), deps());
    expect(store.agent('agent-1')?.failure?.reason).toBe('provider_not_installed');
    missingProvider = false;
    await reconcile(assignment(agent()), deps());
    expect(store.agent('agent-1')).toMatchObject({ appliedRevision: 1, failure: null });
  });

  it('records a launch that fails as internal, and carries on with the next agent', async () => {
    runtime.failNextLaunch = new Error('launcher exploded');
    await reconcile(assignment(agent(), agent({ agent_id: 'agent-2' }, { name: 'other' })), deps());
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'internal',
      detail: 'launcher exploded',
    });
    expect(store.agent('agent-2')?.appliedRevision).toBe(1);
  });
});

describe('planReconcile', () => {
  it('holds an agent whose desired state it does not know', () => {
    const actions = planReconcile({
      assignment: assignment(agent({ desired_state: 'unknown' })),
      context: { dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy },
      rows: [],
      observations: new Map([['agent-1', emptyObservation()]]),
      credentialsChanged: new Set(),
      nowMs: 0,
    });
    expect(actions).toEqual([expect.objectContaining({ kind: 'hold', agentId: 'agent-1' })]);
  });

  it('restarts a running watcher that is being turned off', () => {
    const actions = planReconcile({
      assignment: assignment(agent()),
      context: { dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy },
      rows: [
        {
          agentId: 'agent-1',
          appliedRevision: 1,
          changedAt: '2026-01-01T00:00:00Z',
          failure: null,
        },
      ],
      observations: new Map([
        [
          'agent-1',
          { ...emptyObservation(), alive: true, flags: { enabled: false, spawn: false } },
        ],
      ]),
      credentialsChanged: new Set(),
      nowMs: 0,
    });
    expect(actions).toEqual([expect.objectContaining({ kind: 'start', restart: true })]);
  });

  it('restarts a running host whose local tool broker endpoints moved, waiting out an active turn', () => {
    const live = (localMcpSignature: string | null, busy: string[] = []) => ({
      ...emptyObservation(),
      alive: true,
      flags: { enabled: true, spawn: true },
      health: {
        state: 'connected' as const,
        detail: null,
        since: '2026-01-01T00:00:00Z',
        placements: (busy.length > 0 ? { 'session-1': 'room-1' } : {}) as Record<string, string>,
        busy,
        sessions: (busy.length > 0 ? { 'session-1': 'active' } : {}) as Record<string, 'active'>,
        pid: 4242,
        updatedAt: '2026-01-01T00:00:00Z',
        current: true,
      },
      configured:
        localMcpSignature === null
          ? null
          : {
              provider: 'claude',
              cwd: '/data/workspaces/scout',
              runtimeMode: null,
              permissionMode: null,
              localMcpSignature,
            },
    });
    const plan = (observation: ReturnType<typeof live>, desired?: string) =>
      planReconcile({
        assignment: assignment(agent()),
        context: { dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy },
        rows: [
          {
            agentId: 'agent-1',
            appliedRevision: 1,
            changedAt: '2026-01-01T00:00:00Z',
            failure: null,
          },
        ],
        observations: new Map([['agent-1', observation]]),
        credentialsChanged: new Set(),
        ...(desired === undefined ? {} : { localMcpSignatures: new Map([['agent-1', desired]]) }),
        nowMs: 0,
      });

    // While a session is mid-turn, hold the restart so an in-flight reply is not cut off.
    expect(plan(live('old', ['session-1']), 'new')).toEqual([
      expect.objectContaining({
        kind: 'hold',
        agentId: 'agent-1',
        why: expect.stringContaining('local tool broker endpoints'),
      }),
    ]);
    // Once idle, restart at the same revision.
    expect(plan(live('old'), 'new')).toEqual([
      expect.objectContaining({
        kind: 'start',
        restart: true,
        why: 'its local tool broker endpoints changed',
      }),
    ]);
    // Endpoints already current: no restart for them.
    expect(
      plan(live('same'), 'same').some(
        (action) => 'why' in action && action.why.includes('local tool broker')
      )
    ).toBe(false);
    // No signature said (box mode never reports one): held as before.
    expect(
      plan(live(null), 'new').some(
        (action) => 'why' in action && action.why.includes('local tool broker')
      )
    ).toBe(false);
    // No discovery read: held as before.
    expect(
      plan(live('old')).some(
        (action) => 'why' in action && action.why.includes('local tool broker')
      )
    ).toBe(false);
  });
});

describe('the providers offered', () => {
  it('refuses an agent of a provider this controller does not offer, as box mode does', () => {
    const kiro = agent({}, { provider: 'kiro' });
    const base = { dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy };
    expect(definitionProblem(kiro, base)).toBeNull();
    expect(definitionProblem(kiro, { ...base, offered: PROVIDERS })).toBeNull();
    expect(definitionProblem(kiro, { ...base, offered: BOX_PROVIDERS })).toBe(
      "This controller does not run the provider 'kiro'."
    );
    expect(definitionProblem(agent(), { ...base, offered: BOX_PROVIDERS })).toBeNull();
  });

  it('refuses an agent with a non-absolute working directory', () => {
    const base = { dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy };
    expect(definitionProblem(agent({}, { directory: 'relative' }), base)).toBe(
      "The working directory 'relative' is not an absolute path."
    );
    expect(definitionProblem(agent({}, { directory: '.' }), base)).toBe(
      "The working directory '.' is not an absolute path."
    );
    expect(
      definitionProblem(
        agent({}, { directory: '../../../.local/state/switch/agent-controller' }),
        base
      )
    ).toBe(
      "The working directory '../../../.local/state/switch/agent-controller' is not an absolute path."
    );
  });
});

describe('the agent hosts this machine has room for', () => {
  const three = () =>
    assignment(
      agent({ agent_id: 'agent-1' }, { name: 'one' }),
      agent({ agent_id: 'agent-2' }, { name: 'two' }),
      agent({ agent_id: 'agent-3' }, { name: 'three' })
    );
  const plan = (maxAgentHosts: number | undefined, alive: string[] = []) =>
    planReconcile({
      assignment: three(),
      context: { dataDir: join(dir, 'data'), workspaces: '/data/workspaces', policy },
      rows: alive.map((agentId) => ({
        agentId,
        appliedRevision: 1,
        changedAt: '2026-01-01T00:00:00Z',
        failure: null,
      })),
      observations: new Map(
        ['agent-1', 'agent-2', 'agent-3'].map((agentId) => [
          agentId,
          { ...emptyObservation(), alive: alive.includes(agentId) },
        ])
      ),
      credentialsChanged: new Set(),
      nowMs: 0,
      ...(maxAgentHosts === undefined ? {} : { maxAgentHosts }),
    });

  it('plans exactly as before while the assignment fits', () => {
    expect(plan(3)).toEqual(plan(undefined));
    expect(plan(3).map((action) => action.kind)).toEqual(['start', 'start', 'start']);
  });

  it('holds back the starts past the cap, the running hosts counted first, and says why', () => {
    const actions = plan(2, ['agent-2']);
    expect(actions).toEqual([
      expect.objectContaining({ kind: 'start', agentId: 'agent-1' }),
      {
        kind: 'over_capacity',
        agentId: 'agent-3',
        revision: 1,
        detail:
          'This machine runs at most 2 agent hosts (SWITCH_MAX_AGENT_HOSTS sets it), and 3 are assigned to run here. This one starts once another stops.',
      },
    ]);
  });

  it('reports a held-back agent as over capacity, and starts it once there is room', async () => {
    await reconcile(three(), { ...deps(), maxAgentHosts: 2 });
    expect(runtime.launches().map((launch) => launch.agentId)).toEqual(['agent-1', 'agent-2']);
    const held = store.agent('agent-3');
    expect(held?.failure).toMatchObject({ revision: 1, reason: 'capacity_exceeded' });
    expect(
      mapAgentProcess({
        assignment: three().agents[2]!,
        row: held,
        observation: emptyObservation(),
        relayAttached: false,
        nowMs: clock,
      })
    ).toMatchObject({ process: 'failed', reason: 'capacity_exceeded' });

    // Said once: a second pass leaves the record as it was.
    clock += 60_000;
    await reconcile(three(), { ...deps(), maxAgentHosts: 2 });
    expect(store.agent('agent-3')?.changedAt).toBe(held!.changedAt);
    expect(runtime.launches()).toHaveLength(2);

    // Room again (one stopped, here by raising the cap): it starts, and the record clears.
    await reconcile(three(), { ...deps(), maxAgentHosts: 3 });
    expect(runtime.launches().map((launch) => launch.agentId)).toEqual([
      'agent-1',
      'agent-2',
      'agent-3',
    ]);
    expect(store.agent('agent-3')).toMatchObject({ appliedRevision: 1, failure: null });
  });
});

describe('skills on a split box', () => {
  it('carries skills in the session template and sends empty launch skills without writing <cwd>', async () => {
    runtime.skillsAtLaunch = true;
    const skills = [
      {
        name: 'switch-buddy-onboarding',
        content: '# Onboarding\n',
        files: { 'notes/extra.md': 'Extra\n' },
      },
    ];
    const folder = join(dir, 'ws-split');
    mkdirSync(folder);
    policy = allowInPolicy(policy!, 'agent-1', { bypass: false, directory: folder });
    await reconcile(assignment(agent({}, { name: 'buddy', skills, directory: folder })), deps());
    const launches = runtime.calls.filter((call) => call.kind === 'launch');
    expect(launches).toHaveLength(1);
    const launch = launches[0] as Extract<RuntimeCall, { kind: 'launch' }>;
    expect(launch.options.skills).toEqual([]);
    expect(launch.template.execution?.skills).toEqual(skills);
    expect(existsSync(join(folder, '.switch'))).toBe(false);
  });

  it('elsewhere carries skills in the session template, leaves <cwd> untouched, and prunes legacy .switch/skills', async () => {
    const skills = [{ name: 'switch-buddy-onboarding', content: '# Onboarding\n' }];
    const folder = join(dir, 'ws-here');
    mkdirSync(join(folder, '.switch', 'skills', 'stale'), { recursive: true });
    writeFileSync(join(folder, '.switch', '.gitignore'), '*\n');
    policy = allowInPolicy(policy!, 'agent-1', { bypass: false, directory: folder });
    await reconcile(assignment(agent({}, { name: 'buddy', skills, directory: folder })), deps());
    const launch = runtime.calls.find((call) => call.kind === 'launch') as Extract<
      RuntimeCall,
      { kind: 'launch' }
    >;
    expect(launch.options.skills).toBeUndefined();
    expect(launch.template.execution?.skills).toEqual(skills);
    expect(existsSync(join(folder, '.switch', 'skills', 'switch-buddy-onboarding'))).toBe(false);
    expect(existsSync(join(folder, '.switch', 'skills', 'stale'))).toBe(false);
  });
});

describe('syncDefinitionSkills', () => {
  it('writes skills to <cwd>/.switch/skills/<name>/SKILL.md with .gitignore and prunes removed skills', async () => {
    const { mkdtemp, readFile, readdir, rm } = await import('node:fs/promises');
    const { tmpdir } = await import('node:os');
    const { join } = await import('node:path');
    const { syncDefinitionSkills } = await import('./reconcile');

    const dir = await mkdtemp(join(tmpdir(), 'switch-skills-'));
    try {
      // Empty skills on a fresh workspace leaves no .switch folder behind.
      await syncDefinitionSkills(dir, []);
      expect(await readdir(dir)).toEqual([]);

      // Writing two skills creates .switch/.gitignore and both SKILL.md files.
      await syncDefinitionSkills(dir, [
        { name: 'switch-buddy', content: '# Router\n' },
        { name: 'switch-buddy-onboarding', content: '# Onboarding\n' },
      ]);
      expect(await readFile(join(dir, '.switch', '.gitignore'), 'utf8')).toBe('*\n');
      expect(
        await readFile(join(dir, '.switch', 'skills', 'switch-buddy', 'SKILL.md'), 'utf8')
      ).toBe('# Router\n');
      expect(
        await readFile(
          join(dir, '.switch', 'skills', 'switch-buddy-onboarding', 'SKILL.md'),
          'utf8'
        )
      ).toBe('# Onboarding\n');

      // Dropping one skill prunes its directory while keeping the other.
      await syncDefinitionSkills(dir, [{ name: 'switch-buddy', content: '# Router v2\n' }]);
      expect(await readdir(join(dir, '.switch', 'skills'))).toEqual(['switch-buddy']);
      expect(
        await readFile(join(dir, '.switch', 'skills', 'switch-buddy', 'SKILL.md'), 'utf8')
      ).toBe('# Router v2\n');

      // Dropping the last skill prunes it cleanly too.
      await syncDefinitionSkills(dir, []);
      expect(await readdir(join(dir, '.switch', 'skills'))).toEqual([]);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('refuses to follow symlinks on skill directories or SKILL.md files', async () => {
    const { mkdir, mkdtemp, readFile, rm, symlink, writeFile } = await import('node:fs/promises');
    const { tmpdir } = await import('node:os');
    const { join } = await import('node:path');
    const { syncDefinitionSkills } = await import('./reconcile');

    const root = await mkdtemp(join(tmpdir(), 'switch-skills-symlink-'));
    try {
      const cwd = join(root, 'workspace');
      const outsideDir = join(root, 'outside-dir');
      const outsideFile = join(root, 'outside-file.txt');
      await mkdir(join(cwd, '.switch', 'skills', 'linked-file-skill'), { recursive: true });
      await mkdir(outsideDir, { recursive: true });
      await writeFile(outsideFile, 'original-file\n', 'utf8');

      await symlink(outsideDir, join(cwd, '.switch', 'skills', 'linked-dir-skill'));
      await symlink(outsideFile, join(cwd, '.switch', 'skills', 'linked-file-skill', 'SKILL.md'));

      await syncDefinitionSkills(cwd, [
        { name: 'linked-dir-skill', content: 'overwritten-dir\n' },
        { name: 'linked-file-skill', content: 'overwritten-file\n' },
        { name: 'safe-skill', content: '# Safe\n' },
      ]);

      expect(existsSync(join(outsideDir, 'SKILL.md'))).toBe(false);
      expect(await readFile(outsideFile, 'utf8')).toBe('original-file\n');
      expect(await readFile(join(cwd, '.switch', 'skills', 'safe-skill', 'SKILL.md'), 'utf8')).toBe(
        '# Safe\n'
      );
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
});

describe("an agent's skills as pieces", () => {
  const piece = pieceOf({ name: 'runbook', content: '# Runbook\n' });
  const indexed = (revision = 1) =>
    agent(
      { revision },
      {
        skill_index: {
          skills: [{ name: piece.name, digest: piece.digest, bytes: pieceSize(piece) }],
          own: [0],
        },
      }
    );
  let fails: boolean;
  const withSkills = (): ReconcileDeps => ({
    ...deps(),
    skills: new SkillDelivery({
      fetch: async () => {
        if (fails) throw new Error('down');
        return piece;
      },
      classify: () => 'fetch_failed',
      refreshAssignment: () => {},
      now: () => clock,
      log: silentLogger,
    }),
  });

  beforeEach(() => {
    fails = false;
    runtime.skillStore = (agentId) => localPieceStore(join(dir, 'pieces', agentId));
  });

  it('names them by digest in the config where the host reads pieces', async () => {
    await reconcile(assignment(indexed()), withSkills());
    const [launch] = runtime.launches('agent-1');
    expect(launch!.template.execution!.skillIndex).toEqual({
      skills: [{ name: 'runbook', digest: piece.digest }],
      own: [0],
    });
    expect(launch!.template.execution).not.toHaveProperty('skills');
    expect(existsSync(join(dir, 'pieces', 'agent-1', piece.digest, 'SKILL.md'))).toBe(true);
  });

  it('puts the bodies in the config where it has no store for them', async () => {
    runtime.skillStore = undefined;
    await reconcile(assignment(indexed()), withSkills());
    const [launch] = runtime.launches('agent-1');
    expect(launch!.template.execution!.skills).toEqual([
      { name: 'runbook', content: '# Runbook\n' },
    ]);
    expect(launch!.template.execution).not.toHaveProperty('skillIndex');
  });

  it('starts a new agent at once without a skill it can’t get, then adds it once it comes', async () => {
    const skills = withSkills();
    fails = true;
    await reconcile(assignment(indexed()), skills);
    const [first] = runtime.launches('agent-1');
    expect(first!.template.execution!.skillIndex!.skills).toEqual([]);
    expect(store.agent('agent-1')?.appliedRevision).toBe(1);
    expect(skills.skills!.problemsOf('agent-1')).toEqual([
      { code: 'fetch_failed', names: ['runbook'] },
    ]);
    // Not yet due: nothing again.
    runtime.observation('agent-1').alive = true;
    fails = false;
    await reconcile(assignment(indexed()), skills);
    expect(runtime.launches('agent-1')).toHaveLength(1);
    clock += 30_000;
    await reconcile(assignment(indexed()), skills);
    const last = runtime.launches('agent-1').at(-1)!;
    expect(last.template.execution!.skillIndex!.skills.map((ref) => ref.name)).toEqual(['runbook']);
    expect(last.options.restart).toBe(false);
    expect(skills.skills!.problemsOf('agent-1')).toEqual([]);
  });
});

it('rewrites a live agent stuck on a config too large to read, at the revision it has, without stopping it or replacing its identity', async () => {
  await reconcile(assignment(agent()), deps());
  const stuck = runtime.observation('agent-1');
  stuck.alive = true;
  stuck.configured = null;
  stuck.configProblem = 'too_large';
  // An upgrade changes no revision: the agent's is already applied.
  await reconcile(assignment(agent()), deps());
  const launches = runtime.launches('agent-1');
  expect(launches).toHaveLength(2);
  expect(launches[1]!.options).toMatchObject({ restart: false, replaceIdentity: false });
  expect(runtime.calls.filter((call) => call.kind === 'stop')).toEqual([]);
});

it('leaves an agent whose config a newer Switch wrote as it is, and goes on with the others', async () => {
  const two = () => assignment(agent(), agent({ agent_id: 'agent-2' }, { name: 'other' }));
  runtime.observation('agent-1').configProblem = 'newer';
  await reconcile(two(), deps());
  expect(runtime.launches('agent-1')).toEqual([]);
  expect(runtime.launches('agent-2')).toHaveLength(1);
  expect(store.agent('agent-1')?.failure).toEqual({
    revision: 1,
    reason: 'internal',
    detail: NEWER_CONFIG_DETAIL,
  });
});

it('clears the failure an unreadable config left once it reads again, without a launch', async () => {
  await reconcile(assignment(agent()), deps());
  const running = runtime.observation('agent-1');
  running.alive = true;
  running.flags = { enabled: true, spawn: true };
  running.configProblem = 'newer';
  await reconcile(assignment(agent()), deps());
  expect(store.agent('agent-1')?.failure?.detail).toBe(NEWER_CONFIG_DETAIL);
  // Switch was updated: it reads again, and nothing about the agent changed.
  running.configProblem = undefined;
  await reconcile(assignment(agent()), deps());
  expect(runtime.launches('agent-1')).toHaveLength(1);
  expect(store.agent('agent-1')?.failure).toBeNull();
});

it('keeps a newer-config problem through an observe that didn’t answer', async () => {
  await reconcile(assignment(agent()), deps());
  const running = runtime.observation('agent-1');
  running.alive = true;
  running.flags = { enabled: true, spawn: true };
  running.configProblem = 'newer';
  await reconcile(assignment(agent()), deps());
  expect(store.agent('agent-1')?.failure?.detail).toBe(NEWER_CONFIG_DETAIL);
  // The launcher didn't answer: nothing is known of the config, so nothing changes.
  runtime.agents.set('agent-1', {
    ...emptyObservation(),
    failure: 'The launcher in the agents container is not connected.',
    unobserved: true,
  });
  await reconcile(assignment(agent()), deps());
  expect(store.agent('agent-1')?.failure?.detail).toBe(NEWER_CONFIG_DETAIL);
  expect(runtime.launches('agent-1')).toHaveLength(1);
});

it('words a newer config on a Switch Cloud machine as one updated for its user', async () => {
  runtime.observation('agent-1').configProblem = 'newer';
  await reconcile(assignment(agent()), { ...deps(), box: true });
  expect(store.agent('agent-1')?.failure?.detail).toBe(NEWER_CONFIG_DETAIL_CLOUD);
  expect(store.agent('agent-1')?.failure?.detail).not.toMatch(/Updating Switch/);
});

it('stops an agent asked to stop, whatever its config', async () => {
  await reconcile(assignment(agent()), deps());
  const running = runtime.observation('agent-1');
  running.alive = true;
  running.flags = { enabled: true, spawn: true };
  running.configProblem = 'newer';
  await reconcile(assignment(agent({ revision: 2, desired_state: 'stopped' })), deps());
  expect(runtime.calls.filter((call) => call.kind === 'stop')).toHaveLength(1);
});

it('stops an agent asked to stop while its files can’t be read, and records it only once stopped', async () => {
  await reconcile(assignment(agent()), deps());
  const observe = runtime.observe.bind(runtime);
  runtime.observe = async (agentId) => {
    if (agentId === 'agent-1') throw new Error('EACCES');
    return observe(agentId);
  };
  const stop = runtime.stop.bind(runtime);
  let refuse = true;
  runtime.stop = async (agentId, options) => {
    if (refuse) throw new Error('EACCES');
    return stop(agentId, options);
  };
  const stopped = () => assignment(agent({ revision: 2, desired_state: 'stopped' }));
  await reconcile(stopped(), deps());
  expect(store.agent('agent-1')?.appliedRevision).toBe(1);
  refuse = false;
  await reconcile(stopped(), deps());
  expect(runtime.calls.filter((call) => call.kind === 'stop').length).toBeGreaterThan(0);
  expect(store.agent('agent-1')?.appliedRevision).toBe(2);
});

it('writes a damaged config afresh', async () => {
  runtime.observation('agent-1').configProblem = 'damaged';
  await reconcile(assignment(agent()), deps());
  const [launch] = runtime.launches('agent-1');
  expect(launch!.options).toMatchObject({ replaceIdentity: true });
  expect(store.agent('agent-1')?.failure).toBeNull();
});

it('holds back only an agent whose files can’t be read at all', async () => {
  const observe = runtime.observe.bind(runtime);
  runtime.observe = async (agentId) => {
    if (agentId === 'agent-1') throw new Error('EACCES');
    return observe(agentId);
  };
  await reconcile(assignment(agent(), agent({ agent_id: 'agent-2' }, { name: 'other' })), deps());
  expect(runtime.launches('agent-1')).toEqual([]);
  expect(runtime.launches('agent-2')).toHaveLength(1);
  expect(store.agent('agent-1')?.failure?.detail).toBe(UNOBSERVABLE_DETAIL);
});

describe('a skill that can’t be got holds back nothing else', () => {
  const v1 = pieceOf({ name: 'runbook', content: '# Runbook\n', files: { 'steps.md': 'one' } });
  const v2 = pieceOf({ name: 'runbook', content: '# Runbook, edited\n' });
  const other = pieceOf({ name: 'checklist', content: '# Checklist\n' });
  const entry = (piece: SkillPiece) => ({
    name: piece.name,
    digest: piece.digest,
    bytes: pieceSize(piece),
  });
  const withSet = (revision: number, pieces: SkillPiece[], definition = {}) =>
    agent(
      { revision },
      {
        ...definition,
        skill_index: { skills: pieces.map(entry), own: pieces.map((_, at) => at) },
      }
    );
  const storeDir = () => join(dir, 'pieces', 'agent-1');
  let failing: Set<string>;
  let fetches: string[];
  const delivery = () =>
    new SkillDelivery({
      fetch: async (_agentId, ref) => {
        fetches.push(ref.name);
        if (failing.has(ref.digest)) throw new Error('404 from a pod that renders it otherwise');
        return [v1, v2, other].find((piece) => piece.digest === ref.digest)!;
      },
      classify: () => 'fetch_failed',
      refreshAssignment: () => {},
      now: () => clock,
      log: silentLogger,
    });
  /** The index the last launch wrote, as a store reads it back from beside the config. */
  /** The index the last launch that went through wrote, as a store reads it back from beside the config. */
  let written: SkillIndex | null;
  const lastWritten = () => written;
  const skillsOf = (at = -1) =>
    runtime.launches('agent-1').at(at)!.template.execution!.skillIndex!.skills;

  beforeEach(() => {
    failing = new Set();
    fetches = [];
    written = null;
    const launch = runtime.launch.bind(runtime);
    runtime.launch = async (agentId, template, options) => {
      await launch(agentId, template, options);
      written = structuredClone(template.execution?.skillIndex ?? null);
    };
    runtime.skillStore = () => ({
      ...localPieceStore(storeDir()),
      written: async () => lastWritten(),
    });
  });

  it('keeps the version it has of an edited skill, byte for byte, while another change lands', async () => {
    const skills = delivery();
    const withSkills = { ...deps(), skills };
    await reconcile(assignment(withSet(1, [v1])), withSkills);
    runtime.observation('agent-1').alive = true;
    const before = readFileSync(join(storeDir(), v1.digest, 'steps.md'));
    // The edit's piece fails, and the instructions change too.
    failing.add(v2.digest);
    await reconcile(assignment(withSet(2, [v2], { instructions: 'Be brief.' })), withSkills);
    const launch = runtime.launches('agent-1').at(-1)!;
    expect(launch.template.execution!.instructions).toBe('Be brief.');
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v1.digest }]);
    expect(readFileSync(join(storeDir(), v1.digest, 'steps.md'))).toEqual(before);
    expect(store.agent('agent-1')?.appliedRevision).toBe(2);
    expect(skills.problemsOf('agent-1')).toEqual([
      { code: 'fetch_failed', names: ['runbook'], previous: true },
    ]);
    // Once due and back, the edit lands.
    failing.clear();
    clock += 30_000;
    await reconcile(assignment(withSet(2, [v2], { instructions: 'Be brief.' })), withSkills);
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v2.digest }]);
    expect(skills.problemsOf('agent-1')).toEqual([]);
  });

  it('detaches a failing skill at once, mid-backoff', async () => {
    const skills = delivery();
    const withSkills = { ...deps(), skills };
    failing.add(v1.digest);
    await reconcile(assignment(withSet(1, [v1, other])), withSkills);
    runtime.observation('agent-1').alive = true;
    expect(skillsOf().map((ref) => ref.name)).toEqual(['checklist']);
    // Detached while its retry waits: applied now, and nothing left to retry.
    await reconcile(assignment(withSet(2, [other])), withSkills);
    expect(runtime.launches('agent-1')).toHaveLength(2);
    expect(store.agent('agent-1')?.appliedRevision).toBe(2);
    expect(skills.problemsOf('agent-1')).toEqual([]);
    expect(skills.retryDue()).toEqual(new Set());
    clock += 900_000;
    expect(skills.retryDue()).toEqual(new Set());
  });

  it('tries a skill again when the launch of its retry went unanswered', async () => {
    const skills = delivery();
    const withSkills = { ...deps(), skills };
    failing.add(v1.digest);
    await reconcile(assignment(withSet(1, [v1])), withSkills);
    runtime.observation('agent-1').alive = true;
    // It comes back, but the launch that would add it goes unanswered.
    failing.clear();
    clock += 30_000;
    runtime.failNextLaunch = new LaunchOutcomeUnknown('timed_out');
    await reconcile(assignment(withSet(1, [v1])), withSkills);
    expect(runtime.launches('agent-1')).toHaveLength(2);
    expect(skills.problemsOf('agent-1')).toEqual([{ code: 'fetch_failed', names: ['runbook'] }]);
    expect(skills.retryDue()).toEqual(new Set(['agent-1']));
    // Still due, so tried again, and this time written.
    await reconcile(assignment(withSet(1, [v1])), withSkills);
    expect(runtime.launches('agent-1')).toHaveLength(3);
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v1.digest }]);
    expect(skills.problemsOf('agent-1')).toEqual([]);
  });

  it('after a restart, publishes an agent whose pieces don’t match what is assigned, and restores them', async () => {
    await reconcile(assignment(withSet(1, [v1, other])), { ...deps(), skills: delivery() });
    runtime.observation('agent-1').alive = true;
    // While the controller was down, a piece was deleted.
    rmSync(join(storeDir(), other.digest), { recursive: true });
    const restarted = delivery();
    fetches = [];
    await reconcile(assignment(withSet(1, [v1, other])), { ...deps(), skills: restarted });
    expect(fetches).toEqual(['checklist']);
    expect(existsSync(join(storeDir(), other.digest, 'SKILL.md'))).toBe(true);
    expect(runtime.launches('agent-1')).toHaveLength(2);
    // Checked once: another pass with everything there launches nothing.
    await reconcile(assignment(withSet(1, [v1, other])), { ...deps(), skills: restarted });
    expect(runtime.launches('agent-1')).toHaveLength(2);
  });

  it('after a restart, still says a skill it kept at its previous version, and tries it again', async () => {
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: delivery() });
    runtime.observation('agent-1').alive = true;
    failing.add(v2.digest);
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: delivery() });
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v1.digest }]);
    // A new controller knows nothing but what was written.
    const restarted = delivery();
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: restarted });
    expect(restarted.problemsOf('agent-1')).toEqual([
      { code: 'fetch_failed', names: ['runbook'], previous: true },
    ]);
    failing.clear();
    clock += 30_000;
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: restarted });
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v2.digest }]);
  });

  it('after a restart, tries again with backoff when the launch that would add a skill fails, never marking the agent failed', async () => {
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: delivery() });
    runtime.observation('agent-1').alive = true;
    failing.add(v2.digest);
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: delivery() });
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v1.digest }]);
    // A new controller, the edit now available, but its one launch fails.
    failing.clear();
    const restarted = delivery();
    runtime.failNextLaunch = new Error('the launcher went away');
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: restarted });
    expect(store.agent('agent-1')?.failure).toBeNull();
    expect(restarted.problemsOf('agent-1')).toEqual([{ code: 'write_failed', names: ['runbook'] }]);
    // It waits, then tries again, and lands.
    const launches = runtime.launches('agent-1').length;
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: restarted });
    expect(runtime.launches('agent-1')).toHaveLength(launches);
    clock += 30_000;
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills: restarted });
    expect(runtime.launches('agent-1')).toHaveLength(launches + 1);
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v2.digest }]);
    expect(restarted.problemsOf('agent-1')).toEqual([]);
  });

  it('after a restart, tries again when the launch that would add a skill goes unanswered', async () => {
    failing.add(v1.digest);
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: delivery() });
    runtime.observation('agent-1').alive = true;
    failing.clear();
    const restarted = delivery();
    runtime.failNextLaunch = new LaunchOutcomeUnknown('timed_out');
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: restarted });
    const launches = runtime.launches('agent-1').length;
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: restarted });
    expect(runtime.launches('agent-1')).toHaveLength(launches + 1);
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v1.digest }]);
  });

  it('after a restart, writes again an index that was deleted', async () => {
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: delivery() });
    runtime.observation('agent-1').alive = true;
    // The index beside its config is gone while the controller was down.
    runtime.skillStore = () => ({ ...localPieceStore(storeDir()), written: async () => null });
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: delivery() });
    expect(runtime.launches('agent-1')).toHaveLength(2);
    expect(skillsOf()).toEqual([{ name: 'runbook', digest: v1.digest }]);
  });

  it('after a restart, retries with backoff and says so when the store can’t be checked', async () => {
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: delivery() });
    runtime.observation('agent-1').alive = true;
    let down = true;
    const real = localPieceStore(storeDir());
    runtime.skillStore = () => ({
      ...real,
      written: async () => lastWritten(),
      present: async (refs) => {
        if (down) throw new Error('The launcher did not list the agent’s skills (timed_out).');
        return real.present(refs);
      },
    });
    const restarted = delivery();
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: restarted });
    expect(restarted.problemsOf('agent-1')).toEqual([{ code: 'check_failed', names: [] }]);
    expect(store.agent('agent-1')?.failure).toBeNull();
    // It waits, then checks again once the store answers.
    const launches = runtime.launches('agent-1').length;
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: restarted });
    expect(runtime.launches('agent-1')).toHaveLength(launches);
    down = false;
    clock += 30_000;
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills: restarted });
    expect(restarted.problemsOf('agent-1')).toEqual([]);
  });

  it('launches again a revision whose launch died between its config and its index', async () => {
    const skills = delivery();
    await reconcile(assignment(withSet(1, [v1])), { ...deps(), skills });
    runtime.observation('agent-1').alive = true;
    // The config of revision 2 was written, its index never was: the launch failed.
    runtime.failNextLaunch = new Error('could not put the skill index in place');
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills });
    expect(written?.skills).toEqual([{ name: 'runbook', digest: v1.digest }]);
    expect(store.agent('agent-1')?.appliedRevision).toBe(1);
    // Never recorded applied, so the next pass launches it again, and the pair is in step.
    clock += LAUNCH_GRACE_MS;
    await reconcile(assignment(withSet(2, [v2])), { ...deps(), skills });
    expect(written?.skills).toEqual([{ name: 'runbook', digest: v2.digest }]);
    expect(store.agent('agent-1')?.appliedRevision).toBe(2);
    // A controller that crashed in that window instead finds, on its first
    // check, the written index short of the assignment, and publishes again
    // ('after a restart, still says a skill it kept at its previous version').
  });

  it('forgets the retry of an agent removed from this machine', async () => {
    const skills = delivery();
    const withSkills = { ...deps(), skills };
    failing.add(v1.digest);
    await reconcile(assignment(withSet(1, [v1])), withSkills);
    clock += 30_000;
    expect(skills.retryDue()).toEqual(new Set(['agent-1']));
    await reconcile(assignment(), withSkills);
    expect(skills.retryDue()).toEqual(new Set());
  });
});

it('never writes a config its host could not read back, and says so, leaving the agent as it was', async () => {
  await reconcile(assignment(agent()), deps());
  runtime.observation('agent-1').alive = true;
  const rooms = Object.fromEntries(
    Array.from({ length: 40 }, (_, at) => [`room-${at}`, { instructions: 'x'.repeat(30 * 1024) }])
  );
  const tooLarge = new Map();
  await reconcile(assignment(agent({ revision: 2 }, { room_settings: rooms })), {
    ...deps(),
    configTooLarge: tooLarge,
  });
  expect(runtime.launches('agent-1')).toHaveLength(1);
  expect(store.agent('agent-1')?.appliedRevision).toBe(1);
  expect(store.agent('agent-1')?.failure).toEqual({
    reason: 'config_too_large',
    revision: 2,
    detail: configTooLargeDetail('rooms', true),
  });
  // Its rooms are what is large, not its skills.
  expect(tooLarge.get('agent-1')).toBe('rooms');
});

it('starts a stopped host on its last settings when its new ones are too large, or says it isn’t running', async () => {
  await reconcile(assignment(agent()), deps());
  const firstConfig = runtime.launches('agent-1')[0]!.template;
  // Stopped and started: its host is down, and the new settings are too large.
  runtime.observation('agent-1').alive = false;
  runtime.observation('agent-1').configured = {
    provider: 'claude',
    cwd: firstConfig.start.input.cwd,
    runtimeMode: null,
    permissionMode: null,
    localMcpSignature: '',
  };
  const big = agent({ revision: 2 }, { instructions: 'x'.repeat(1100 * 1024) });
  await reconcile(assignment(big), deps());
  const launches = runtime.launches('agent-1');
  expect(launches).toHaveLength(2);
  expect(launches[1]!.template).toEqual(firstConfig);
  expect(store.agent('agent-1')?.failure?.detail).toBe(configTooLargeDetail('instructions', true));
  // Running on them, the config isn't built again on every pass, only after the wait.
  runtime.observation('agent-1').alive = true;
  runtime.observation('agent-1').flags = { enabled: true, spawn: true };
  const failedAt = store.agent('agent-1')?.changedAt;
  clock += 60_000;
  await reconcile(assignment(big), deps());
  expect(store.agent('agent-1')?.changedAt).toBe(failedAt);
  clock += CONFIG_TOO_LARGE_RETRY_MS;
  await reconcile(assignment(big), deps());
  expect(store.agent('agent-1')?.changedAt).toBe(new Date(clock).toISOString());
  // Its host dying on them starts again on the next pass, on its last settings.
  runtime.observation('agent-1').alive = false;
  await reconcile(assignment(big), deps());
  expect(runtime.launches('agent-1')).toHaveLength(3);
  expect(runtime.launches('agent-1')[2]!.template).toEqual(firstConfig);
  // Where what was written can't be read back, it says it isn't running.
  runtime.readsWrittenConfig = false;
  runtime.observation('agent-1').alive = false;
  await reconcile(
    assignment(agent({ revision: 3 }, { instructions: 'y'.repeat(1100 * 1024) })),
    deps()
  );
  expect(runtime.launches('agent-1')).toHaveLength(3);
  expect(store.agent('agent-1')?.failure?.detail).toBe(configTooLargeDetail('instructions', false));
});

it('fits inline skills for a host that can’t read pieces into the config it reads, saying which it left out', async () => {
  const big = (name: string) => ({ name, content: 'x'.repeat(300 * 1024) });
  const skills = new SkillDelivery({
    fetch: async () => {
      throw new Error('unused');
    },
    classify: () => 'fetch_failed',
    refreshAssignment: () => {},
    now: () => clock,
    log: silentLogger,
  });
  // No store for its pieces: an older launcher's host.
  runtime.skillStore = () => null;
  await reconcile(
    assignment(agent({}, { skills: [big('one'), big('two'), big('three'), big('four')] })),
    { ...deps(), skills }
  );
  const [launch] = runtime.launches('agent-1');
  const kept = launch!.template.execution!.skills!.map((s) => s.name);
  const [problem] = skills.problemsOf('agent-1');
  // The first ones, in order, as many as fit; the rest named as left out.
  expect(kept.length).toBeGreaterThan(0);
  expect([...kept, ...problem!.names]).toEqual(['one', 'two', 'three', 'four']);
  expect(problem!.code).toBe('launcher_outdated');
  expect(Buffer.byteLength(JSON.stringify(launch!.template))).toBeLessThanOrEqual(1024 * 1024);
});

it('keeps the running set’s pieces until a launch that replaces it is written', async () => {
  const pieceA = pieceOf({ name: 'a', content: '# A\n' });
  const pieceB = pieceOf({ name: 'b', content: '# B\n' });
  const pieceC = pieceOf({ name: 'c', content: '# C\n' });
  const byDigest = new Map([pieceA, pieceB, pieceC].map((p) => [p.digest, p]));
  const withPiece = (revision: number, piece: SkillPiece) =>
    agent(
      { revision },
      {
        skill_index: {
          skills: [{ name: piece.name, digest: piece.digest, bytes: pieceSize(piece) }],
          own: [0],
        },
      }
    );
  const storeDir = join(dir, 'pieces', 'agent-1');
  runtime.skillStore = () => localPieceStore(storeDir);
  const skills = new SkillDelivery({
    fetch: async (_agentId, ref) => byDigest.get(ref.digest)!,
    classify: () => 'fetch_failed',
    refreshAssignment: () => {},
    now: () => clock,
    log: silentLogger,
  });
  const withSkills = { ...deps(), skills };
  const has = (piece: SkillPiece) => existsSync(join(storeDir, piece.digest));
  // A runs, twice, so the controller knows the set before.
  await reconcile(assignment(withPiece(1, pieceA)), withSkills);
  await reconcile(assignment(withPiece(2, pieceA)), withSkills);
  // C's launch fails, and fails again on its retry: A is still the running config.
  runtime.failNextLaunch = new Error('launch failed');
  await reconcile(assignment(withPiece(3, pieceC)), withSkills);
  runtime.failNextLaunch = new Error('launch failed');
  clock += LAUNCH_GRACE_MS;
  await reconcile(assignment(withPiece(3, pieceC)), withSkills);
  expect(has(pieceA)).toBe(true);
  // B is written: C (never run) goes; A stays one set more, for a host still copying it.
  clock += LAUNCH_GRACE_MS;
  await reconcile(assignment(withPiece(4, pieceB)), withSkills);
  expect(runtime.launches('agent-1').at(-1)!.template.execution!.skillIndex!.skills[0]!.name).toBe(
    'b'
  );
  expect(has(pieceA)).toBe(true);
  expect(has(pieceB)).toBe(true);
  expect(has(pieceC)).toBe(false);
});

it('retries an agent already current whose store couldn’t be listed, without failing its revision', async () => {
  const piece = pieceOf({ name: 'runbook', content: '# Runbook\n' });
  const indexed = agent(
    {},
    {
      skill_index: {
        skills: [{ name: piece.name, digest: piece.digest, bytes: pieceSize(piece) }],
        own: [0],
      },
    }
  );
  const real = localPieceStore(join(dir, 'pieces', 'agent-1'));
  let down = false;
  runtime.skillStore = () => ({
    ...real,
    present: async (refs) => {
      if (down) throw new Error('timed out');
      return real.present(refs);
    },
  });
  const skills = new SkillDelivery({
    fetch: async () => piece,
    classify: () => 'fetch_failed',
    refreshAssignment: () => {},
    now: () => clock,
    log: silentLogger,
  });
  const withSkills = { ...deps(), skills };
  await reconcile(assignment(indexed), withSkills);
  // Current, and running: its host restarts (a new login, say) while the store is down.
  down = true;
  runtime.observation('agent-1').configProblem = 'too_large';
  await reconcile(assignment(indexed), withSkills);
  expect(store.agent('agent-1')?.failure).toBeNull();
  expect(runtime.launches('agent-1')).toHaveLength(1);
  // Once due, it is tried again by itself, and goes through.
  down = false;
  runtime.observation('agent-1').configProblem = undefined;
  clock += 30_000;
  await reconcile(assignment(indexed), withSkills);
  expect(runtime.launches('agent-1')).toHaveLength(2);
});

it('names an older host on this machine, not a launcher, when inline skills had to be trimmed for it', async () => {
  const big = (name: string) => ({ name, content: 'x'.repeat(300 * 1024) });
  const skills = new SkillDelivery({
    fetch: async () => {
      throw new Error('unused');
    },
    classify: () => 'fetch_failed',
    refreshAssignment: () => {},
    now: () => clock,
    log: silentLogger,
  });
  runtime.skillStore = (agentId) => localPieceStore(join(dir, 'pieces', agentId));
  await reconcile(assignment(agent()), deps());
  // Its host outlived a controller update and runs an older bundle.
  runtime.observation('agent-1').outdated = true;
  await reconcile(
    assignment(
      agent({ revision: 2 }, { skills: [big('one'), big('two'), big('three'), big('four')] })
    ),
    { ...deps(), skills }
  );
  expect(skills.problemsOf('agent-1').map((p) => p.code)).toEqual(['host_outdated']);
});

it('counts an unanswered launch as unknown: nothing failed, nothing pruned, and the retry lands', async () => {
  const pieceA = pieceOf({ name: 'a', content: '# A\n' });
  const pieceB = pieceOf({ name: 'b', content: '# B\n' });
  const byDigest = new Map([pieceA, pieceB].map((p) => [p.digest, p]));
  const withPiece = (revision: number, piece: SkillPiece) =>
    agent(
      { revision },
      {
        skill_index: {
          skills: [{ name: piece.name, digest: piece.digest, bytes: pieceSize(piece) }],
          own: [0],
        },
      }
    );
  const storeDir = join(dir, 'pieces', 'agent-1');
  runtime.skillStore = () => localPieceStore(storeDir);
  const skills = new SkillDelivery({
    fetch: async (_agentId, ref) => byDigest.get(ref.digest)!,
    classify: () => 'fetch_failed',
    refreshAssignment: () => {},
    now: () => clock,
    log: silentLogger,
  });
  const withSkills = { ...deps(), skills };
  await reconcile(assignment(withPiece(1, pieceA)), withSkills);
  await reconcile(assignment(withPiece(2, pieceA)), withSkills);
  // B's launch goes unanswered: it may still land.
  runtime.failNextLaunch = new LaunchOutcomeUnknown('timed_out');
  await reconcile(assignment(withPiece(3, pieceB)), withSkills);
  expect(store.agent('agent-1')).toMatchObject({ appliedRevision: 2, failure: null });
  expect(existsSync(join(storeDir, pieceA.digest))).toBe(true);
  expect(existsSync(join(storeDir, pieceB.digest))).toBe(true);
  // The next pass launches again, and lands, every piece there.
  clock += LAUNCH_GRACE_MS;
  await reconcile(assignment(withPiece(3, pieceB)), withSkills);
  expect(store.agent('agent-1')).toMatchObject({ appliedRevision: 3, failure: null });
  expect(runtime.launches('agent-1').at(-1)!.template.execution!.skillIndex!.skills[0]!.name).toBe(
    'b'
  );
  expect(existsSync(join(storeDir, pieceB.digest))).toBe(true);
});
