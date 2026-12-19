import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  allowInPolicy,
  type DevicePolicy,
  disallowInPolicy,
  emptyDevicePolicy,
} from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { silentLogger } from './log';
import { BOX_PROVIDERS } from './providers';
import { definitionProblem, planReconcile, reconcile, type ReconcileDeps } from './reconcile';
import { emptyObservation } from './runtime';
import { type AgentAssignment, type Assignment, PROVIDERS } from './schemas';
import type { GivenLogin } from './sealed-logins';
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
    expect(store.agent('agent-1')?.failure).toMatchObject({
      reason: 'definition_invalid',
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
    expect(store.agent('agent-1')?.failure?.reason).toBe('definition_invalid');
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
