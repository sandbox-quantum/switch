import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { createServer, type Server } from 'node:net';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import type { AgentBridgeEvent } from '@sandboxaq/switch-agent-runtime';
import { callOperation, SESSION_SELECTOR_HEADERS } from '@sandboxaq/switch-agent-runtime/hosted';
import {
  allowInPolicy,
  type DeviceConsentNeed,
  emptyDevicePolicy,
  openHubStream,
  pieceOf,
  pieceSize,
  sealAgentSecret,
  sealProviderLogin,
  writeDevicePolicy,
} from '@switch-console/agent-providers';
import { writeNodeCli } from '@switch-console/agent-providers/testing';
import { grokBuildEnabled, setGrokBuildEnabled } from '@switch-console/shared';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  type ControllerDeps,
  type ControllerExit,
  ensureRelayCredentials,
  runController,
} from './controller';
import { DevicePolicySource } from './device-policy';
import { ConfigurationError } from './errors';
import { adoptIdentity } from './handover';
import { silentLogger } from './log';
import { ProviderRechecks } from './provider-rechecks';
import type { LocalRelay } from './relay';
import type { AgentAssignment, StatusReport } from './schemas';
import { CONTROLLER_CREDENTIAL, FileSecretStore, MemorySecretStore, SEALING_KEY } from './secrets';
import { type ReleaseInstaller, SelfUpdater, type UpdateAttempt } from './self-update';
import { localPieceStore } from './skill-delivery';
import type { Confirmation } from './start-guard';
import { PathProviderLocator } from './status';
import { ControllerStore } from './store';
import { buildWatcherTemplate } from './template';
import { FakeCore } from './testing/fake-core';
import { FakeLocator, FakeRuntime } from './testing/fake-runtime';

function agent(revision: number, overrides: Partial<AgentAssignment> = {}): AgentAssignment {
  return {
    agent_id: 'agent-1',
    revision,
    desired_state: 'running',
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
    },
    ...overrides,
  };
}

async function waitFor(condition: () => boolean, what: string, timeoutMs = 15_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${what}.`);
    await delay(10);
  }
}

let dir: string;
let core: FakeCore;
let store: ControllerStore;
let secrets: FileSecretStore;
let runtime: FakeRuntime;
let stop: AbortController;
let running: Promise<ControllerExit> | null;
let watchers: AbortController[];
let blockers: Server[];

function deps(server = core.url): ControllerDeps {
  store.saveIdentity({
    controllerId: core.controllerId,
    server,
    name: 'test-box',
    enrolledAt: '2026-01-01T00:00:00Z',
  });
  return {
    store,
    secrets,
    runtime: runtime.build,
    locator: new FakeLocator(),
    rechecks: new ProviderRechecks(),
    refreshPath: async () => {},
    providerSeed: [],
    tools: async () => [],
    fetch,
    openWebSocket: core.openWebSocket,
    log: silentLogger,
    dataDir: dir,
    workspacesFor: () => join(dir, 'workspaces'),
    devicePolicy: new DevicePolicySource(dir, silentLogger),
    version: '0.1.0',
    deviceId: 'd'.repeat(64),
    updatedBy: 'self',
    selfUpdate: null,
    supervised: false,
    box: false,
    now: Date.now,
    random: () => 0,
    timing: {
      resyncMs: 60_000,
      statusPollMs: 20,
      statusMinGapMs: 10,
      defaultReportWithinS: 60,
      streamIdleMs: 2_000,
      streamInitialBackoffMs: 10,
      streamMaxBackoffMs: 50,
      streamSuspendedRetryMs: 30,
      eventBufferLimit: 100,
    },
  };
}

const quiet = { debug: () => {}, warn: () => {}, error: () => {} };

/** The agent's watcher, as the runtime runs it in the controller's process: its stream comes from the controller. */
function watcher(agentId = 'agent-1') {
  const events: AgentBridgeEvent[] = [];
  const controller = new AbortController();
  watchers.push(controller);
  const credentials = runtime.credentials.get(agentId)!;
  const stream = runtime.openStream!(agentId)({
    creds: { agentId, apiEndpoint: credentials.endpoint, token: credentials.token },
    connectionId: `controller-${agentId}`,
    scope: 'all',
    filter: 'addressed',
    spawnCapable: true,
    rooms: [],
    onEvent: (event) => void events.push(event),
    onGap: () => {},
    onEvicted: () => {},
    log: quiet,
    signal: controller.signal,
  });
  stream.start();
  return { stream, events };
}

function addressed(sequence: number) {
  return {
    type: 'message',
    room_id: 'room-a',
    bridge_id: null,
    channel_type: null,
    payload: {
      addressed: true,
      sender: '@person:example.org',
      sender_name: 'Person',
      message_id: `$m${sequence}`,
      body: 'hi',
      timestamp: sequence,
    },
    missed: { count: 0, reason: null },
  };
}

/** What the watcher of `agent(1)` was launched from. */
function runtimeTemplate() {
  return buildWatcherTemplate({
    agentId: 'agent-1',
    provider: 'claude',
    definition: agent(1).definition,
    cwd: '/data/workspaces/scout',
    credentialsPath: '/data/agents/agent-1/credentials.json',
    binaryPath: '/usr/bin/claude',
  });
}

async function freePort(): Promise<number> {
  const server = createServer();
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = (server.address() as { port: number }).port;
  await new Promise<void>((resolve) => server.close(() => resolve()));
  return port;
}

function reportsFor(agentId: string): StatusReport['agents'] {
  return core.statusReports.flatMap((report) =>
    report.agents.filter((entry) => entry.agent_id === agentId)
  );
}

beforeEach(async () => {
  dir = mkdtempSync(join(tmpdir(), 'controller-loop-'));
  core = new FakeCore();
  await core.start();
  store = ControllerStore.open(join(dir, 'controller.db'));
  secrets = new FileSecretStore(join(dir, 'secrets'));
  await secrets.set(CONTROLLER_CREDENTIAL, core.credential);
  runtime = new FakeRuntime();
  stop = new AbortController();
  running = null;
  watchers = [];
  blockers = [];
  core.rooms.set('agent-1', ['room-a']);
});

afterEach(async () => {
  for (const controller of watchers) controller.abort();
  for (const blocker of blockers) blocker.close();
  stop.abort();
  await running?.catch(() => {});
  vi.useRealTimers();
  await core.stop();
  store.close();
  // maxRetries/retryDelay: Windows can hold a just-closed database or watcher
  // handle open for a little while after this process believes it is done
  // with it, so an immediate removal can answer EBUSY or ENOTEMPTY briefly.
  rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
});

describe('runController', () => {
  it('reports it delivers secrets wherever it keeps a sealing key, its agents in process or not', async () => {
    const features = async (overrides: Partial<ControllerDeps>) => {
      core.statusReports.length = 0;
      stop = new AbortController();
      running = runController({ ...deps(), ...overrides }, stop.signal);
      await waitFor(() => core.statusReports.length > 0, 'a status report');
      const reported = core.statusReports.at(-1)!.controller.features;
      stop.abort();
      await running;
      running = null;
      return reported;
    };
    const withSecrets = [
      'provider.login.browser',
      'skills.isolated',
      'skills.pieces',
      'skills.rooms',
      'provider.login.kiro_choice',
      'agent.secrets',
      'controller.unsupervised',
    ];
    expect(await features({})).toEqual(withSecrets);
    runtime.hubSecrets = true;
    expect(await features({})).toEqual(withSecrets);
    // A credential handed over with no sealing key: nothing to open secrets with.
    const memory = new MemorySecretStore(
      { [CONTROLLER_CREDENTIAL]: core.credential },
      'handed over on stdin'
    );
    expect(await features({ secrets: memory })).toEqual([
      'provider.login.browser',
      'skills.isolated',
      'skills.pieces',
      'skills.rooms',
      'provider.login.kiro_choice',
      'controller.unsupervised',
    ]);
  });

  it('opens a secret over the hub for the agent the hub connection is signed for', async () => {
    runtime.hubSecrets = true;
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const { publicKey } = JSON.parse((await secrets.get(SEALING_KEY))!) as { publicKey: string };
    const credentials = runtime.credentials.get('agent-1')!;
    // A runtime whose hosts open secrets over the hub is told which controller does.
    expect(credentials.controllerId).toBe(core.controllerId);
    const scope = {
      controllerId: core.controllerId,
      agentId: 'agent-1',
      secretId: 'secret-1',
      name: 'EXAMPLE_API_KEY',
      delivery: 'env' as const,
      expiresAt: null,
    };
    const value = 'example-secret-value';
    const host = new AbortController();
    const openStream = openHubStream(credentials.hub, undefined, {
      controllerId: credentials.controllerId!,
    });
    openStream({
      creds: { agentId: 'agent-1', apiEndpoint: credentials.endpoint, token: credentials.token },
      connectionId: 'hub-host',
      scope: 'all',
      filter: 'addressed',
      rooms: [],
      onEvent: async () => {},
      onGap: async () => {},
      onEvicted: () => {},
      log: quiet,
      signal: host.signal,
    }).start();
    watchers.push(host);
    const openSecret = openStream.openSecret!;
    await waitFor(() => reportsFor('agent-1').at(-1)?.attached === true, 'the host on the hub');
    expect(await openSecret({ scope, sealed: sealAgentSecret({ publicKey, scope, value }) })).toBe(
      value
    );
    const other = { ...scope, agentId: 'agent-2' };
    await expect(
      openSecret({ scope: other, sealed: sealAgentSecret({ publicKey, scope: other, value }) })
    ).rejects.toThrow(/another agent \(agent-2\)/);
  });

  it("opens an agent's secret with this machine's key only for this controller and that agent", async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const { publicKey } = JSON.parse((await secrets.get(SEALING_KEY))!) as { publicKey: string };
    const openSecret = runtime.openStream!('agent-1').openSecret!;
    const scope = {
      controllerId: core.controllerId,
      agentId: 'agent-1',
      secretId: 'secret-1',
      name: 'EXAMPLE_API_KEY',
      delivery: 'env' as const,
      expiresAt: null,
    };
    const value = 'example-secret-value';
    const sealedFor = (sealedScope: typeof scope) => ({
      scope: sealedScope,
      sealed: sealAgentSecret({ publicKey, scope: sealedScope, value }),
    });
    expect(await openSecret(sealedFor(scope))).toBe(value);
    // Its sessions' secret files are kept under this controller's own id.
    expect(openSecret.controllerId).toBe(core.controllerId);
    // Switch naming another agent or machine is refused before anything is opened.
    await expect(openSecret(sealedFor({ ...scope, agentId: 'agent-2' }))).rejects.toThrow(
      /another agent \(agent-2\)/
    );
    await expect(
      openSecret(sealedFor({ ...scope, controllerId: 'controller-other' }))
    ).rejects.toThrow(/another machine \(controller-other\)/);
    await expect(runtime.openStream!('agent-2').openSecret!(sealedFor(scope))).rejects.toThrow(
      /another agent \(agent-1\)/
    );
    // An in-process runtime's credentials name no controller: its hosts are handed the opener.
    expect(runtime.credentials.get('agent-1')!.controllerId).toBeUndefined();
  });

  it('starts the agent pointed at its relay, relays its events, confirms them upstream, and exits when revoked', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);

    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const credentials = runtime.credentials.get('agent-1')!;
    expect(credentials.endpoint).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
    expect(credentials.token).toMatch(/^swlr_/);
    expect(store.relayPort()).toBe(Number(new URL(credentials.endpoint).port));
    // Nothing assigned yet when the stream first opened: every agent starts at head.
    expect(core.opens[0]).toEqual({});

    const { events } = watcher();
    await waitFor(
      () => reportsFor('agent-1').some((entry) => entry.process === 'running' && entry.attached),
      'a status report with the agent attached'
    );
    core.pushEvent('agent-1', 1, addressed(1));
    await waitFor(() => events.length === 1, 'the event at the watcher');
    expect(events[0]).toMatchObject({ type: 'message', room_id: 'room-a', sequence: 1 });
    await waitFor(
      () => core.beats.some((beat) => beat['agent-1'] === 1),
      'the watcher’s confirmation beaten upstream'
    );
    expect(store.cursors().get('agent-1')).toBe(1);

    const forwarded = await callOperation(
      {
        identity: { endpoint: credentials.endpoint, agentId: 'agent-1', token: credentials.token },
        connectionId: 'controller-agent-1',
        selector: { [SESSION_SELECTOR_HEADERS.sessionId]: 'session-1' },
        room: null,
        mediaDir: dir,
        cwd: dir,
        deadConnection: () => 'dead',
      },
      'post_message',
      { body: 'hello' }
    );
    expect(forwarded.isError).toBeFalsy();
    const op = core.requests.findLast((r) => r.path === '/agents/agent-1/ops/post_message')!;
    expect(op.headers['x-switch-agent-id']).toBe('agent-1');
    expect(op.headers.authorization).toMatch(/^Bearer access-token-/);

    core.revoke();
    expect(await running).toBe('revoked');
    expect(runtime.calls).toEqual(
      expect.arrayContaining([
        { kind: 'stop', agentId: 'agent-1', wait: false },
        { kind: 'deleteCredentials', agentId: 'agent-1' },
      ])
    );
    expect(await secrets.get(CONTROLLER_CREDENTIAL)).toBeNull();
    expect(store.revokedAt()).not.toBeNull();
    expect(runtime.closed).toBe(true);
    await expect(fetch(`${credentials.endpoint}/version`)).rejects.toThrow();
  }, 20_000);

  it('serves an isolated agent its events on the hub over the relay, and moves it in-process when that changes', async () => {
    const isolatedAgent = agent(1);
    isolatedAgent.definition.isolation = 'isolated';
    core.setAssignment({ revision: 1, agents: [isolatedAgent] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    expect(runtime.launches('agent-1')[0]!.options.isolation).toBe('isolated');
    const credentials = runtime.credentials.get('agent-1')!;
    const events: AgentBridgeEvent[] = [];
    const own = new AbortController();
    watchers.push(own);
    openHubStream(credentials.hub)({
      creds: { agentId: 'agent-1', apiEndpoint: credentials.endpoint, token: credentials.token },
      connectionId: 'isolated-host',
      scope: 'all',
      filter: 'addressed',
      rooms: [],
      onEvent: (event) => void events.push(event),
      onGap: () => {},
      onEvicted: () => {},
      log: quiet,
      signal: own.signal,
    }).start();
    await waitFor(
      () => reportsFor('agent-1').at(-1)?.attached === true,
      'the isolated host attached'
    );
    core.pushEvent('agent-1', 1, addressed(1));
    await waitFor(() => events.length === 1, 'the event on the hub');
    await waitFor(() => store.cursors().get('agent-1') === 1, 'its cursor confirmed');

    core.setAssignment({ revision: 2, agents: [agent(2)] });
    core.push('assignment.changed', { revision: 2 });
    await waitFor(() => runtime.launches('agent-1').length === 2, 'a restart in-process');
    expect(runtime.launches('agent-1')[1]!.options.isolation).toBe('shared');
    const { events: inProcess } = watcher();
    core.pushEvent('agent-1', 2, addressed(2));
    await waitFor(() => inProcess.length === 1, 'the next event at the host in the controller');
    expect(inProcess[0]!.sequence).toBe(2);
    expect(events).toHaveLength(1);
    stop.abort();
    expect(await running).toBe('stopped');
  }, 20_000);

  it('reopens the stream with the confirmed cursors, and follows attach and detach live', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const { stream, events } = watcher();
    await waitFor(() => reportsFor('agent-1').at(-1)?.attached === true, 'the watcher attached');
    core.pushEvent('agent-1', 5, addressed(5));
    await waitFor(() => events.length === 1, 'the event');
    await waitFor(() => store.cursors().get('agent-1') === 5, 'the cursor confirmed');

    await stream.replacePlacements({ 'session-1': 'room-a' });

    core.forgetConnection();
    await waitFor(() => core.opens.length === 2, 'a new connection');
    expect(core.opens[1]).toEqual({ 'agent-1': 5 });
    await waitFor(() => core.streamCount === 1, 'the new stream attached');
    core.pushEvent('agent-1', 6, addressed(6));
    await waitFor(() => events.length === 2, 'the next event, once');
    expect(events.map((event) => event.sequence)).toEqual([5, 6]);

    await waitFor(() => reportsFor('agent-1').at(-1)?.attached === true, 'attached');
    core.push('agent.detached', { agent_id: 'agent-1', reason: 'unassigned' });
    await waitFor(() => reportsFor('agent-1').at(-1)?.attached === false, 'detached');
    core.push('agent.attached', { agent_id: 'agent-1', from_seq: 6, rooms: ['room-a'] });
    await waitFor(() => reportsFor('agent-1').at(-1)?.attached === true, 'attached again');

    core.setAssignment({ revision: 2, agents: [agent(2)] });
    core.assignment.agents[0]!.definition.model = 'opus';
    core.push('assignment.changed', { revision: 2 });
    await waitFor(
      () => runtime.launches('agent-1').length === 2,
      'the new revision handed to the agent host'
    );
    expect(runtime.launches('agent-1')[1]!.options.restart).toBe(false);
    expect(runtime.launches('agent-1')[1]!.template.start.input.model).toEqual({ id: 'opus' });
    stop.abort();
    expect(await running).toBe('stopped');
  }, 20_000);

  it('restarts an agent host whose credentials predate the hub, so it comes back on the hub', async () => {
    const port = await freePort();
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    store.saveRelayPort(port);
    store.saveAssignment(core.assignment, '"1"', '2026-01-01T00:00:00Z');
    store.recordApplied('agent-1', 1, '2026-01-01T00:00:00Z');
    await runtime.launch('agent-1', runtimeTemplate(), {
      isolation: 'isolated',
      restart: false,
      replaceIdentity: false,
      clearTakenOver: false,
    });
    // As a controller from before the hub wrote them: the relay and a token, no hub.
    await runtime.writeCredentials('agent-1', {
      endpoint: `http://127.0.0.1:${port}`,
      token: 'swlr_old',
      hub: '',
      providerLogin: null,
    });
    runtime.calls.length = 0;
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'a restart');
    expect(runtime.launches('agent-1')[0]!.options.restart).toBe(true);
    expect(runtime.credentials.get('agent-1')).toMatchObject({
      endpoint: `http://127.0.0.1:${port}`,
      hub: `ws://127.0.0.1:${port}/hub`,
    });
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('points a watcher at the relay’s new port, and restarts it, when its old one is taken', async () => {
    const port = await freePort();
    const blocker = createServer();
    blockers.push(blocker);
    await new Promise<void>((resolve) => blocker.listen(port, '127.0.0.1', resolve));
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    store.saveRelayPort(port);
    store.saveAssignment(core.assignment, '"1"', '2026-01-01T00:00:00Z');
    store.recordApplied('agent-1', 1, '2026-01-01T00:00:00Z');
    await runtime.launch('agent-1', runtimeTemplate(), {
      isolation: 'shared',
      restart: false,
      replaceIdentity: false,
      clearTakenOver: false,
    });
    await runtime.writeCredentials('agent-1', {
      endpoint: `http://127.0.0.1:${port}`,
      token: 'swlr_old',
      hub: `ws://127.0.0.1:${port}/hub`,
      providerLogin: null,
    });
    runtime.calls.length = 0;
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'a restart');
    expect(runtime.launches('agent-1')[0]!.options.restart).toBe(true);
    expect(runtime.credentials.get('agent-1')!.endpoint).not.toBe(`http://127.0.0.1:${port}`);
    expect(store.relayPort()).not.toBe(port);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('exits as taken over when another instance opens the controller stream', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => core.streamCount === 1, 'the controller stream');
    const token = await (
      await fetch(`${core.url}/v1/management/controllers/${core.controllerId}/token`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ credential: core.credential }),
      })
    ).json();
    await fetch(`${core.url}/v1/controllers/${core.controllerId}/connection`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token.access_token}`,
      },
      body: JSON.stringify({ client: 'other', client_version: '0', cursors: {} }),
    });
    expect(await running).toBe('taken_over');
    expect(runtime.calls.filter((call) => call.kind === 'stop')).toEqual([]);
  });

  it('checks every provider again on request, with a fresh PATH, and reports it before answering', async () => {
    const locator = new FakeLocator();
    locator.missing.add('codex');
    const rechecks = new ProviderRechecks();
    let pathRefreshes = 0;
    core.setAssignment({ revision: 1, agents: [] });
    running = runController(
      {
        ...deps(),
        locator,
        rechecks,
        refreshPath: async () => {
          pathRefreshes += 1;
        },
      },
      stop.signal
    );
    const codexIn = (report: StatusReport | undefined) =>
      report?.providers.find((entry) => entry.provider === 'codex')?.installed;
    await waitFor(() => codexIn(core.statusReports.at(-1)) === false, 'codex reported missing');

    // Installed since: only a recheck finds it before the check goes stale.
    locator.missing.delete('codex');
    await rechecks.run();

    expect(pathRefreshes).toBe(1);
    expect(codexIn(core.statusReports.at(-1))).toBe(true);
  });

  it('finds a CLI installed while it runs within about a minute, without a recheck', async () => {
    const locator = new FakeLocator();
    locator.missing.add('codex');
    let clock = Date.now();
    core.setAssignment({ revision: 1, agents: [] });
    running = runController({ ...deps(), locator, now: () => clock }, stop.signal);
    const codex = () =>
      core.statusReports.at(-1)?.providers.find((entry) => entry.provider === 'codex');
    await waitFor(() => codex()?.installed === false, 'codex reported missing');

    locator.missing.delete('codex');
    // The status poll sweeps every few seconds; the missing check expires within the minute.
    clock += 60_000;
    await waitFor(() => codex()?.installed === true, 'codex reported installed');
    expect(codex()?.version).toBe('1.2.3');
  });

  it('reads PATH again when Switch asks for one provider’s recheck, so a CLI in a new folder is found', async () => {
    const first = join(dir, 'bin-first');
    const added = join(dir, 'bin-added');
    mkdirSync(first);
    mkdirSync(added);
    let path = first;
    let pathRefreshes = 0;
    core.setAssignment({ revision: 1, agents: [] });
    running = runController(
      {
        ...deps(),
        locator: new PathProviderLocator(() => path, join(dir, 'probe-home')),
        refreshPath: async () => {
          pathRefreshes += 1;
          path = [first, added].join(delimiter);
        },
      },
      stop.signal
    );
    const codex = () =>
      core.statusReports.at(-1)?.providers.find((entry) => entry.provider === 'codex');
    await waitFor(() => codex()?.installed === false, 'codex reported missing');

    // Installed into a folder the login shell's PATH has only gained since.
    await writeNodeCli(added, 'codex', 'console.log("codex-cli 0.130.0")');
    core.addOperation({
      id: 'op-recheck',
      kind: 'provider.recheck',
      agent_id: null,
      params: { provider: 'codex' },
      created_at: '2026-01-01T00:00:00Z',
    });
    core.push('operation.pending', {
      operation_id: 'op-recheck',
      kind: 'provider.recheck',
      agent_id: null,
    });
    await waitFor(() => core.results.has('op-recheck'), 'the recheck answered');
    expect(pathRefreshes).toBe(1);
    expect(core.results.get('op-recheck')).toMatchObject({
      outcome: 'succeeded',
      output: { provider: { provider: 'codex', installed: true, version: '0.130.0' } },
    });
    expect(codex()).toMatchObject({ installed: true, version: '0.130.0' });
  });

  it('says it can restart only when supervised, and refuses a restart run by hand with why', async () => {
    core.setAssignment({ revision: 1, agents: [] });
    running = runController(deps(), stop.signal);
    await waitFor(() => core.statusReports.length > 0, 'a status report');
    expect(core.statusReports.at(-1)?.controller.features).not.toContain('controller.restart');
    expect(core.statusReports.at(-1)?.controller.features).toContain('controller.unsupervised');
    core.addOperation({
      id: 'op-restart',
      kind: 'controller.restart',
      agent_id: null,
      params: {},
      created_at: '2026-01-01T00:00:00Z',
    });
    core.push('operation.pending', {
      operation_id: 'op-restart',
      kind: 'controller.restart',
      agent_id: null,
    });
    await waitFor(() => core.results.has('op-restart'), 'the restart answered');
    expect(core.results.get('op-restart')).toMatchObject({
      outcome: 'failed',
      error: {
        code: 'not_supervised',
        message: expect.stringContaining('Restart it on the machine'),
      },
    });
    stop.abort();
    expect(await running).toBe('stopped');

    stop = new AbortController();
    const before = core.statusReports.length;
    running = runController({ ...deps(), supervised: true }, stop.signal);
    await waitFor(() => core.statusReports.length > before, 'a status report');
    expect(core.statusReports.at(-1)?.controller.features).toContain('controller.restart');
    expect(core.statusReports.at(-1)?.controller.features).not.toContain('controller.unsupervised');
  });

  it('makes the cursor provider Grok Build as its server says, and checks the providers again', async () => {
    const rechecks = new ProviderRechecks();
    let pathRefreshes = 0;
    core.setAssignment({ revision: 1, agents: [] });
    core.featureFlags = { grok_build: true };
    try {
      running = runController(
        {
          ...deps(),
          rechecks,
          refreshPath: async () => {
            pathRefreshes += 1;
          },
        },
        stop.signal
      );
      await waitFor(() => grokBuildEnabled(), 'grok_build turned on');
      await waitFor(() => pathRefreshes === 1, 'the providers checked again');

      // The next answer turns it off: a recheck reports, and the flag's change checks again.
      core.featureFlags = { grok_build: false };
      await rechecks.run();
      await waitFor(() => !grokBuildEnabled(), 'grok_build turned off');
      await waitFor(() => pathRefreshes === 3, 'the providers checked again');

      // A server that sends no flags leaves it off, and checks nothing more.
      core.featureFlags = undefined;
      await rechecks.run();
      expect(grokBuildEnabled()).toBe(false);
      expect(pathRefreshes).toBe(4);
    } finally {
      setGrokBuildEnabled(false);
    }
  });

  it('refuses a recheck while the controller is not running', async () => {
    await expect(new ProviderRechecks().run()).rejects.toThrow(/not connected/);
  });

  it('applies what the device allows its agents as it changes, and tells Console what waits on it', async () => {
    const told: DeviceConsentNeed[][] = [];
    const bypassing = agent(1, { definition: { ...agent(1).definition, auto_approve: true } });
    core.setAssignment({ revision: 1, agents: [bypassing] });
    running = runController(
      { ...deps(), tellConsentNeeds: (needs) => void told.push(needs) },
      stop.signal
    );
    const modes = () =>
      runtime.launches('agent-1').map((launch) => launch.template.start.input.runtimeMode);

    await waitFor(() => modes().length === 1, 'the agent started');
    expect(modes()).toEqual(['approval-required']);
    await waitFor(() => told.at(-1)?.length === 1, 'Console told what waits');
    expect(told.at(-1)).toEqual([
      { agentId: 'agent-1', name: 'scout', displayName: null, bypass: true, directory: null },
    ]);
    await waitFor(
      () =>
        reportsFor('agent-1').some((entry) =>
          entry.detail?.includes('Allow it on this device: Switch Console asks, or run ')
        ),
      'Switch told the agent asks'
    );

    await writeDevicePolicy(
      dir,
      allowInPolicy(emptyDevicePolicy(), 'agent-1', { bypass: true, directory: null })
    );
    await waitFor(() => modes().length === 2, 'the agent given bypass');
    expect(modes()[1]).toBe('full-access');
    await waitFor(() => told.at(-1)?.length === 0, 'Console told nothing waits');

    await writeDevicePolicy(dir, emptyDevicePolicy());
    await waitFor(() => modes().length === 3, 'bypass taken back');
    expect(modes()[2]).toBe('approval-required');
  });

  it('drops Switch Console asks from allow refusals when no consent channel is wired', async () => {
    const outsideDir = join(tmpdir(), 'switch-outside-workspaces');
    const bypassing = agent(1, { definition: { ...agent(1).definition, auto_approve: true } });
    const outside = agent(1, {
      agent_id: 'agent-2',
      definition: { ...agent(1).definition, name: 'builder', directory: outsideDir },
    });
    core.setAssignment({ revision: 1, agents: [bypassing, outside] });
    running = runController(deps(), stop.signal);

    await waitFor(
      () =>
        reportsFor('agent-1').some((entry) => entry.detail?.includes('has not allowed')) &&
        reportsFor('agent-2').some((entry) => entry.detail?.includes('has not allowed')),
      'both allow refusals reported'
    );
    const bypassDetail = reportsFor('agent-1').at(-1)?.detail ?? '';
    const directoryDetail = reportsFor('agent-2').at(-1)?.detail ?? '';
    for (const detail of [bypassDetail, directoryDetail]) {
      expect(detail).not.toContain('Switch Console asks');
      expect(detail).toMatch(/Run `.* allow '.*'` on the host to allow it\./);
    }
  });

  it('runs pending operations when nudged', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the first start');
    const probesBefore = runtime.probes;
    core.addOperation({
      id: 'op-restart',
      kind: 'agent.restart',
      agent_id: 'agent-1',
      params: {},
      created_at: '2026-01-01T00:00:00Z',
    });
    core.addOperation({
      id: 'op-recheck',
      kind: 'provider.recheck',
      agent_id: null,
      params: { provider: 'claude' },
      created_at: '2026-01-01T00:00:00Z',
    });
    core.addOperation({
      id: 'op-login',
      kind: 'provider.login',
      agent_id: null,
      params: { provider: 'claude', method: 'device_code' },
      created_at: '2026-01-01T00:00:00Z',
    });
    core.push('operation.pending', {
      operation_id: 'op-restart',
      kind: 'agent.restart',
      agent_id: 'agent-1',
    });
    await waitFor(() => core.results.size === 3, 'three operation results');
    expect(core.results.get('op-restart')).toEqual({ outcome: 'succeeded' });
    expect(core.results.get('op-recheck')).toMatchObject({ outcome: 'succeeded' });
    expect(core.results.get('op-login')).toMatchObject({
      outcome: 'failed',
      error: { code: 'operation_unsupported' },
    });
    expect(runtime.launches('agent-1')).toHaveLength(2);
    expect(runtime.launches('agent-1')[1]!.options).toMatchObject({
      restart: true,
      clearTakenOver: true,
    });
    expect(runtime.probes).toBeGreaterThan(probesBefore);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('warms the agent host for a room when Switch asks, and only warns when it cannot', async () => {
    const warnings: string[] = [];
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(
      { ...deps(), log: { ...silentLogger, warn: (message) => void warnings.push(message) } },
      stop.signal
    );
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    await waitFor(() => core.streamCount === 1, 'the stream attached');

    runtime.warmFailure = new Error('not running here');
    core.push('agent.warm', { agent_id: 'agent-1', room_id: 'room-a' });
    await waitFor(() => warnings.some((w) => w.includes('warm')), 'the warning');

    runtime.warmFailure = null;
    core.push('agent.warm', { agent_id: 'agent-1', room_id: 'room-a' });
    await waitFor(() => runtime.warms.length === 1, 'the warm');
    expect(runtime.warms).toEqual([{ agentId: 'agent-1', roomId: 'room-a' }]);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('takes up a login given to the machine on demand, and moves its agent onto it', async () => {
    runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the first start');
    await waitFor(() => core.publicKey !== null, 'the machine registering its key');
    expect(runtime.launches('agent-1')[0]!.options.isolation).toBe('shared');
    expect(runtime.credentials.get('agent-1')?.providerLogin).toBeNull();

    core.sealedLogins.set('claude', {
      revision: 1,
      sealed: sealProviderLogin({
        publicKey: core.publicKey!,
        controllerId: core.controllerId,
        provider: 'claude',
        login: { kind: 'setup-token', credential: 'sk-ant-oat-given' },
      }),
    });
    core.addOperation({
      id: 'op-give',
      kind: 'provider.login',
      agent_id: null,
      params: { provider: 'claude', method: 'sealed', revision: 1 },
      created_at: '2026-01-01T00:00:00Z',
    });
    core.push('operation.pending', {
      operation_id: 'op-give',
      kind: 'provider.login',
      agent_id: null,
    });
    await waitFor(() => core.results.has('op-give'), 'the login taken up');
    expect(core.results.get('op-give')).toMatchObject({
      outcome: 'succeeded',
      output: { provider: { auth: 'ok', auth_source: 'sealed' } },
    });
    await waitFor(() => runtime.launches('agent-1').length === 2, 'the agent moved onto it');
    const moved = runtime.launches('agent-1')[1]!;
    expect(moved.options).toMatchObject({ isolation: 'isolated', restart: true });
    expect(moved.template.start.input.env).toMatchObject({
      CLAUDE_CODE_OAUTH_TOKEN: 'sk-ant-oat-given',
    });
    expect(runtime.credentials.get('agent-1')?.providerLogin).toMatchObject({
      provider: 'claude',
      revision: '1',
    });
    await waitFor(
      () =>
        core.statusReports.some(
          (report) =>
            report.providers.find((entry) => entry.provider === 'claude')?.auth_source === 'sealed'
        ),
      'a status report saying Claude is ready through the given login'
    );
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('resyncs after the stream drops and reconnects', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the first start');
    core.setAssignment({ revision: 2, agents: [agent(2)] });
    core.closeStreams();
    await waitFor(() => runtime.launches('agent-1').length === 2, 'a resync on reconnect');
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('reconciles the cached assignment while the server is unreachable', async () => {
    store.saveAssignment({ revision: 1, agents: [agent(1)] }, '"1"', '2026-01-01T00:00:00Z');
    store.recordApplied('agent-1', 1, '2026-01-01T00:00:00Z');
    await runtime.writeCredentials('agent-1', {
      endpoint: 'http://127.0.0.1:1',
      token: 'swlr_k',
      hub: 'ws://127.0.0.1:1/hub',
      providerLogin: null,
    });
    runtime.calls.length = 0;
    await core.stop();
    running = runController(deps('http://127.0.0.1:1'), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent restored from cache');
    expect(runtime.launches('agent-1')[0]!.options.restart).toBe(false);
    expect(runtime.credentials.get('agent-1')!.endpoint).not.toBe('http://127.0.0.1:1');
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('stops every agent while its owner is suspended, keeps its credential, and starts them once let in again', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');

    core.suspendOwner();
    await waitFor(
      () => runtime.calls.some((call) => call.kind === 'stop' && call.agentId === 'agent-1'),
      'the agent stopped'
    );
    // Held stopped, on disk too, so a restart starts nothing either.
    const saved = store.cachedAssignment();
    expect(saved.kind === 'saved' && saved.assignment.agents[0]!.desired_state).toBe('stopped');
    expect(await secrets.get(CONTROLLER_CREDENTIAL)).toBe(core.credential);
    expect(store.revokedAt()).toBeNull();
    expect(runtime.calls).not.toContainEqual({ kind: 'deleteCredentials', agentId: 'agent-1' });

    core.liftOwnerSuspension({ revision: 3, agents: [agent(3)] });
    await waitFor(() => runtime.launches('agent-1').length === 2, 'the agent started again');
    expect(await Promise.race([running, delay(50).then(() => 'running')])).toBe('running');
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('starts nothing from its saved assignment while its owner is still suspended', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    core.suspendOwner();
    await waitFor(() => {
      const saved = store.cachedAssignment();
      return saved.kind === 'saved' && saved.assignment.agents[0]!.desired_state === 'stopped';
    }, 'the stopped assignment saved');
    stop.abort();
    expect(await running).toBe('stopped');

    stop = new AbortController();
    running = runController(deps(), stop.signal);
    await waitFor(
      () => core.requests.filter((r) => r.path.endsWith('/token')).length >= 2,
      'a refused exchange after the restart'
    );
    await delay(100);
    expect(runtime.launches('agent-1')).toHaveLength(1);
  });

  it('exits as revoked when the credential exchange is refused as revoked', async () => {
    core.revoked = true;
    running = runController(deps(), stop.signal);
    expect(await running).toBe('revoked');
    expect(await secrets.get(CONTROLLER_CREDENTIAL)).toBeNull();
  });

  it('runs on an adopted identity with the credential in memory, and writes it nowhere', async () => {
    const handedDir = mkdtempSync(join(tmpdir(), 'controller-handed-'));
    const handed = ControllerStore.open(join(handedDir, 'controller.db'));
    try {
      adoptIdentity(
        handed,
        {
          controllerId: core.controllerId,
          server: core.url,
          name: 'console-box',
          now: new Date('2026-01-01T00:00:00Z'),
        },
        handedDir
      );
      const memory = new MemorySecretStore(
        { [CONTROLLER_CREDENTIAL]: core.credential },
        'handed over on stdin'
      );
      core.setAssignment({ revision: 1, agents: [agent(1)] });
      running = runController(
        { ...deps(), store: handed, secrets: memory, dataDir: handedDir },
        stop.signal
      );
      await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
      core.revoke();
      expect(await running).toBe('revoked');
      expect(await memory.get(CONTROLLER_CREDENTIAL)).toBeNull();
      expect(handed.revokedAt()).not.toBeNull();
      expect(existsSync(join(handedDir, 'secrets'))).toBe(false);
      for (const name of readdirSync(handedDir))
        if (!name.startsWith('controller.db'))
          throw new Error(`The controller wrote ${name} into its data directory.`);
      for (const name of readdirSync(handedDir))
        expect(readFileSync(join(handedDir, name)).includes(core.credential)).toBe(false);
    } finally {
      handed.close();
      rmSync(handedDir, { recursive: true, force: true });
    }
  });

  it('runs against the server URL its parent moved it to', async () => {
    const moved = deps('https://old-address.example.com');
    expect(
      adoptIdentity(
        store,
        { controllerId: core.controllerId, server: core.url, name: 'test-box', now: new Date() },
        dir
      )
    ).toBe('server_changed');
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(moved, stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    expect(store.identity()?.server).toBe(core.url);
  });

  it('refuses to run without an identity or a credential', async () => {
    const empty = ControllerStore.open(join(dir, 'empty.db'));
    try {
      const unenrolled = runController({ ...deps(), store: empty }, stop.signal);
      await expect(unenrolled).rejects.toThrow(/not enrolled/);
      await expect(unenrolled).rejects.toBeInstanceOf(ConfigurationError);
    } finally {
      empty.close();
    }
    const enrolled = deps();
    await secrets.delete(CONTROLLER_CREDENTIAL);
    store.markRevoked('2026-01-02T00:00:00Z');
    const wiped = runController(enrolled, stop.signal);
    await expect(wiped).rejects.toThrow(/revoked at/);
    await expect(wiped).rejects.toBeInstanceOf(ConfigurationError);
  });
});

describe('the release Switch names', () => {
  function selfUpdate() {
    const installed: string[] = [];
    const installer: ReleaseInstaller = {
      unavailable: null,
      prepare: async () => {},
      activate: async (version) => void installed.push(version),
    };
    let attempt: UpdateAttempt | null = null;
    const updater = new SelfUpdater({
      version: '0.1.0',
      installer,
      download: async () => join(dir, 'never-written.tgz'),
      attempts: { last: () => attempt, save: (saved) => void (attempt = saved) },
      guard: null,
      supervised: true,
      log: silentLogger,
      now: Date.now,
    });
    return { updater, installed };
  }

  const release = {
    version: '0.2.0',
    url: 'https://example.invalid/switch-agent-controller-0.2.0.tgz',
    sha256: 'c'.repeat(64),
  };

  it('is installed while no session is mid-turn, and the controller ends to restart on it', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    core.controllerRelease = release;
    const { updater, installed } = selfUpdate();
    running = runController({ ...deps(), selfUpdate: updater }, stop.signal);
    expect(await running).toBe('restarting');
    expect(installed).toEqual(['0.2.0']);
  });

  it('confirms the update to this release before it takes an offer, and takes none until a confirm has run and no revert is under way', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    core.controllerRelease = release;
    // Three answers are needed. The reports starting up sends may be fewer
    // when they come close together (a loaded CI runner), and the next
    // periodic one would be a minute off: a second keeps the test short.
    core.reportWithinS = 1;
    const { updater, installed } = selfUpdate();
    // A confirm that throws is tried again on the next answer, as is one under way.
    const answers: (Confirmation | Error)[] = [new Error('EACCES'), 'reverting', 'none'];
    const confirmations: string[] = [];
    running = runController(
      {
        ...deps(),
        selfUpdate: updater,
        confirmUpdate: async () => {
          confirmations.push(`confirm with ${installed.length} installed`);
          const answer = answers.shift() ?? 'none';
          if (answer instanceof Error) throw answer;
          return answer;
        },
      },
      stop.signal
    );
    expect(await running).toBe('restarting');
    expect(confirmations).toEqual([
      'confirm with 0 installed',
      'confirm with 0 installed',
      'confirm with 0 installed',
    ]);
    expect(installed).toEqual(['0.2.0']);
  });

  it('waits while an agent host that does not report busy sessions has any, and says so in the status', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    const { updater, installed } = selfUpdate();
    running = runController({ ...deps(), selfUpdate: updater }, stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    runtime.observation('agent-1').health!.placements = { 'session-1': 'room-a' };
    core.controllerRelease = release;
    await waitFor(
      () => core.statusReports.some((report) => report.update?.state === 'waiting_idle'),
      'a status saying the update waits'
    );
    expect(core.statusReports.at(-1)?.update).toEqual({ target: '0.2.0', state: 'waiting_idle' });
    expect(installed).toEqual([]);
    runtime.observation('agent-1').health!.placements = {};
    expect(await running).toBe('restarting');
    expect(installed).toEqual(['0.2.0']);
  });

  it('waits only while a session is mid-turn when the agent host says which are', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    const { updater, installed } = selfUpdate();
    running = runController({ ...deps(), selfUpdate: updater }, stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const health = runtime.observation('agent-1').health!;
    health.placements = { 'session-1': 'room-a', 'session-2': 'room-b' };
    health.busy = ['session-1'];
    core.controllerRelease = release;
    await waitFor(
      () => core.statusReports.some((report) => report.update?.state === 'waiting_idle'),
      'a status saying the update waits'
    );
    expect(installed).toEqual([]);
    health.busy = [];
    expect(await running).toBe('restarting');
    expect(installed).toEqual(['0.2.0']);
  });

  /**
   * A controller whose agent's one skill can't be got at first, with only the
   * status poll ticking, at a clock the test sets (the resync is a minute
   * away), and every assignment pull and piece download counted.
   */
  async function waitingOnASkill() {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const at = { clock: Date.now(), failPulls: false };
    const piece = pieceOf({ name: 'runbook', content: '# Runbook\n' });
    const asked: string[] = [];
    let pulls = 0;
    const base = deps();
    const timing = { ...base.timing, streamIdleMs: 10 * 60_000 };
    runtime.skillStore = (agentId) => localPieceStore(join(dir, 'pieces', agentId));
    const entry = (revision: number, desired_state: 'running' | 'stopped' = 'running') =>
      agent(revision, {
        desired_state,
        definition: {
          ...agent(revision).definition,
          skill_index: {
            skills: [{ name: piece.name, digest: piece.digest, bytes: pieceSize(piece) }],
            own: [0],
          },
        },
      });
    core.setAssignment({ revision: 1, agents: [entry(1)] });
    running = runController(
      {
        ...base,
        timing,
        now: () => at.clock,
        fetch: (input, init) => {
          const url = String(input instanceof Request ? input.url : input);
          if (url.includes(`/skills/${piece.digest}`)) asked.push(url);
          if (url.endsWith('/assignment')) {
            pulls += 1;
            if (at.failPulls) return Promise.reject(new TypeError('fetch failed'));
          }
          return fetch(input, init);
        },
      },
      stop.signal
    );
    // Not there yet: the agent starts without it, and the skill waits out its backoff.
    await waitFor(() => runtime.launches('agent-1').length === 1 && asked.length === 1, 'a launch');
    expect(runtime.launches('agent-1')[0]!.template.execution?.skillIndex?.skills ?? []).toEqual(
      []
    );
    // Polls until nothing it reports changes, so no reconcile comes from a status change.
    const poll = async (times: number) => {
      for (let tick = 0; tick < times; tick++) {
        vi.advanceTimersByTime(timing.statusPollMs);
        await delay(50);
      }
    };
    await poll(10);
    expect(asked).toHaveLength(1);
    return { at, piece, asked, pulls: () => pulls, entry, poll };
  }

  it('tries a skill that couldn’t be got again once its backoff is over, without waiting for a resync', async () => {
    const { at, piece, asked, poll } = await waitingOnASkill();
    core.skillPieces.set(piece.digest, {
      body: JSON.stringify({
        name: piece.name,
        digest: piece.digest,
        files: [...piece.files].map(([path, data]) => ({ path, bytes: data.toString('base64') })),
      }),
    });
    at.clock += 31_000;
    await poll(10);
    expect(asked).toHaveLength(2);
    await waitFor(
      () =>
        runtime.launches('agent-1').at(-1)!.template.execution?.skillIndex?.skills?.[0]?.digest ===
        piece.digest,
      'the agent given the skill',
      3_000
    );
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('doesn’t wake to pull for a skill retry of an agent it wouldn’t start', async () => {
    const { at, pulls, entry, poll } = await waitingOnASkill();
    // Stopped since: its retry stays due, but no reconcile would start it.
    core.setAssignment({ revision: 2, agents: [entry(2, 'stopped')] });
    at.clock += 31_000;
    await poll(10);
    await waitFor(() => !runtime.observation('agent-1').alive, 'the agent stopped', 3_000);
    const settled = pulls();
    for (let round = 0; round < 6; round++) {
      at.clock += 31_000;
      await poll(5);
    }
    expect(pulls()).toBe(settled);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('wakes for a parked agent’s skill retry again once a start outside the plan tried it', async () => {
    const { at, piece, asked, poll } = await waitingOnASkill();
    // Taken over elsewhere: its retry comes due, but no reconcile starts it, so it is parked.
    const observed = runtime.observation('agent-1');
    observed.alive = false;
    observed.takenOver = { at: 'x', reason: 'Console on laptop', connectionId: 'c' };
    at.clock += 31_000;
    await poll(10);
    expect(asked).toHaveLength(1);
    // Its owner restarts it: a start that isn't a reconcile's plan, and the skill is tried.
    core.addOperation({
      id: 'op-restart',
      kind: 'agent.restart',
      agent_id: 'agent-1',
      params: {},
      created_at: '2026-01-01T00:00:00Z',
    });
    core.push('operation.pending', {
      operation_id: 'op-restart',
      kind: 'agent.restart',
      agent_id: 'agent-1',
    });
    await waitFor(() => core.results.has('op-restart') && asked.length === 2, 'the restart');
    // Until nothing it reports changes, so no reconcile comes from a status change.
    await poll(10);
    expect(asked).toHaveLength(2);
    core.skillPieces.set(piece.digest, {
      body: JSON.stringify({
        name: piece.name,
        digest: piece.digest,
        files: [...piece.files].map(([path, data]) => ({ path, bytes: data.toString('base64') })),
      }),
    });
    // Its next try follows its backoff (60 s), not the ten-minute resync.
    at.clock += 61_000;
    await poll(10);
    expect(asked).toHaveLength(3);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('doesn’t wake to pull for a skill retry while the last pull failed', async () => {
    const { at, pulls, poll } = await waitingOnASkill();
    at.failPulls = true;
    at.clock += 31_000;
    await poll(5);
    // One try when the retry came due; it failed, so no more every 30 s.
    const tried = pulls();
    for (let round = 0; round < 6; round++) {
      at.clock += 31_000;
      await poll(5);
    }
    expect(pulls()).toBe(tried);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('reports at the attached floor once a report taken after the socket attached went out', async () => {
    // The status poll runs only when the test ticks it, at a clock the test
    // set, so each tick's decision is known as soon as it returns. Reports the
    // controller sends for itself (attaching, a provider check landing) come
    // whenever they come, so none is counted: each check waits for a report
    // taken at the clock the tick ran at.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const start = Date.now();
    let clock = start;
    const due: unknown[] = [];
    const base = deps();
    // Pings are on the faked interval too: the socket must not time out unpinged.
    const timing = { ...base.timing, streamIdleMs: 10 * 60_000 };
    const log = {
      ...silentLogger,
      debug: (message: string, fields?: Record<string, unknown>) => {
        if (message === 'A periodic status report is due') due.push(fields?.withinS);
      },
    };
    const poll = () => vi.advanceTimersByTime(timing.statusPollMs);
    const reportedAt = (at: number) =>
      waitFor(
        () => core.statusReports.some((report) => report.seq >= at),
        `a report taken at ${at - start}ms`
      );
    // A ping is delivered after `connection_state`, so its answer means the
    // controller took in what the socket said when it attached.
    const attachedSocket = async (what: string) => {
      await waitFor(() => core.streamCount === 1, what);
      const beats = core.beats.length;
      vi.advanceTimersByTime(core.heartbeatIntervalS * 1000);
      await waitFor(() => core.beats.length > beats, `${what}: a ping answered`);
    };
    core.reportWithinS = 1;
    core.attachedReportWithinS = 5;
    core.setAssignment({ revision: 1, agents: [] });
    running = runController({ ...base, timing, log, now: () => clock }, stop.signal);
    await attachedSocket('attached');
    expect(due).toEqual([]);

    // `report_within_s` after attaching: this report settles the socket.
    clock += 1_100;
    poll();
    expect(due).toEqual([1]);
    await reportedAt(clock);
    // Past `report_within_s`, short of `attached_report_within_s`.
    clock += 1_100;
    poll();
    clock += 3_400;
    poll();
    expect(due).toEqual([1]);
    // `attached_report_within_s` after the report that settled it.
    clock += 500;
    poll();
    expect(due).toEqual([1, 5]);
    await reportedAt(clock);

    // A new socket starts over at `report_within_s`.
    core.closeStreams();
    await attachedSocket('attached again');
    clock += 1_100;
    poll();
    expect(due).toEqual([1, 5, 1]);
    await reportedAt(clock);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('is left alone by a controller that does not update itself', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    core.controllerRelease = release;
    running = runController(deps(), stop.signal);
    await waitFor(() => core.statusReports.length >= 2, 'two status reports');
    expect(core.statusReports.every((report) => report.update === undefined)).toBe(true);
    stop.abort();
    expect(await running).toBe('stopped');
  });
});

describe('an agent host that outlived the controller on another bundle', () => {
  const restarts = () =>
    runtime.launches('agent-1').filter((call) => call.options.restart === true);

  it('is restarted onto this controller’s bundle once none of its sessions is mid-turn, and only once', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const observation = runtime.observation('agent-1');
    observation.outdated = true;
    observation.health!.placements = { 'session-1': 'room-a' };
    observation.health!.busy = ['session-1'];
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(restarts()).toEqual([]);

    observation.health!.busy = [];
    await waitFor(() => restarts().length === 1, 'the outdated agent host restarted');
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(restarts()).toHaveLength(1);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('is not restarted again while it stays on another bundle, within the retry wait', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    runtime.observation('agent-1').outdated = true;
    await waitFor(() => restarts().length === 1, 'the outdated agent host restarted');
    runtime.observation('agent-1').outdated = true;
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(restarts()).toHaveLength(1);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('is taken with its relay token as a bearer, with a warning, until it is restarted onto this bundle', async () => {
    const warnings: string[] = [];
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(
      { ...deps(), log: { ...silentLogger, warn: (message) => void warnings.push(message) } },
      stop.signal
    );
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    const { endpoint, token } = runtime.credentials.get('agent-1')!;
    // Mid-turn on the bundle from before the controller's upgrade: not restarted yet.
    const observation = runtime.observation('agent-1');
    observation.outdated = true;
    observation.health!.placements = { 'session-1': 'room-a' };
    observation.health!.busy = ['session-1'];
    const asBearer = () =>
      fetch(`${endpoint}/agents/agent-1/ops/post_message`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ body: 'the turn’s reply' }),
      });
    expect((await asBearer()).status).toBe(200);
    expect(
      warnings.filter((w) => w.startsWith('Took a relay token sent as a bearer'))
    ).toHaveLength(1);

    observation.health!.busy = [];
    await waitFor(() => restarts().length === 1, 'the outdated agent host restarted');
    const refused = await asBearer();
    expect(refused.status).toBe(401);
    expect(JSON.stringify(await refused.json())).toMatch(/relay_signature_required/);
    stop.abort();
    expect(await running).toBe('stopped');
  });

  it('is left alone when it runs this controller’s bundle', async () => {
    core.setAssignment({ revision: 1, agents: [agent(1)] });
    running = runController(deps(), stop.signal);
    await waitFor(() => runtime.launches('agent-1').length === 1, 'the agent started');
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(restarts()).toEqual([]);
    stop.abort();
    expect(await running).toBe('stopped');
  });
});

describe('ensureRelayCredentials', () => {
  const login = {
    status: 'connected' as const,
    provider: 'claude' as const,
    revision: '1',
    kind: 'setup-token' as const,
    credential: 'sk-ant-oat-given',
  };

  function fakeRelay() {
    const registered = new Map<string, string>();
    let minted = 0;
    return {
      registered,
      relay: {
        endpoint: 'http://127.0.0.1:43210',
        hubUrl: 'ws://127.0.0.1:43210/hub',
        isRegistered: (agentId: string, token: string) => registered.get(agentId) === token,
        register: (agentId: string, token: string) => void registered.set(agentId, token),
        mint: (agentId: string) => {
          const token = `swlr_${++minted}`;
          registered.set(agentId, token);
          return token;
        },
      } as unknown as LocalRelay,
    };
  }

  it('rewrites the file, keeping its token, when the given login changes', async () => {
    const runtime = new FakeRuntime();
    const { relay } = fakeRelay();
    const deps = { runtime, relay, log: silentLogger, controllerId: 'controller-1' };
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(true);
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(false);
    expect(await ensureRelayCredentials('agent-1', login, deps)).toBe(true);
    expect(runtime.credentials.get('agent-1')).toMatchObject({
      token: 'swlr_1',
      providerLogin: login,
    });
    expect(await ensureRelayCredentials('agent-1', login, deps)).toBe(false);
    // The same login with its fields in another order is the same login.
    const reordered = {
      credential: login.credential,
      kind: login.kind,
      revision: login.revision,
      provider: login.provider,
      status: login.status,
    };
    expect(await ensureRelayCredentials('agent-1', reordered, deps)).toBe(false);
    expect(await ensureRelayCredentials('agent-1', { ...login, revision: '2' }, deps)).toBe(true);
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(true);
    expect(runtime.credentials.get('agent-1')).toMatchObject({
      token: 'swlr_1',
      providerLogin: null,
    });
  });

  it('removes what the agent host wrote of a login withdrawn or replaced, and only then', async () => {
    const runtime = new FakeRuntime();
    const { relay } = fakeRelay();
    const deps = { runtime, relay, log: silentLogger, controllerId: 'controller-1' };
    const forgotten = () => runtime.calls.filter((call) => call.kind === 'forgetProviderLogin');
    await ensureRelayCredentials('agent-1', null, deps);
    await ensureRelayCredentials('agent-1', login, deps);
    await ensureRelayCredentials('agent-1', login, deps);
    // Given for the first time, or unchanged: nothing to remove.
    expect(forgotten()).toEqual([]);
    await ensureRelayCredentials('agent-1', { ...login, revision: '2' }, deps);
    expect(forgotten()).toHaveLength(1);
    await ensureRelayCredentials('agent-1', null, deps);
    expect(forgotten()).toEqual([
      { kind: 'forgetProviderLogin', agentId: 'agent-1' },
      { kind: 'forgetProviderLogin', agentId: 'agent-1' },
    ]);
    await ensureRelayCredentials('agent-1', null, deps);
    expect(forgotten()).toHaveLength(2);
  });

  it('logs a login it could not remove as an error, and still rewrites the file', async () => {
    const runtime = new FakeRuntime();
    const { relay } = fakeRelay();
    const errors: { message: string; fields?: Record<string, unknown> }[] = [];
    const log = {
      ...silentLogger,
      error: (message: string, fields?: Record<string, unknown>) =>
        void errors.push({ message, fields }),
    };
    const deps = { runtime, relay, log, controllerId: 'controller-1' };
    await ensureRelayCredentials('agent-1', login, deps);
    runtime.failNextForget = new Error('EACCES: permission denied');
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(true);
    expect(runtime.credentials.get('agent-1')?.providerLogin).toBeNull();
    expect(errors).toEqual([
      {
        message: 'Could not remove a provider login Switch no longer gives an agent',
        fields: { agentId: 'agent-1', provider: 'claude', error: 'EACCES: permission denied' },
      },
    ]);
  });

  it('names this controller in the file only for a runtime that opens secrets over the hub', async () => {
    const runtime = new FakeRuntime();
    const { relay } = fakeRelay();
    const deps = { runtime, relay, log: silentLogger, controllerId: 'controller-1' };
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(true);
    expect(runtime.credentials.get('agent-1')!.controllerId).toBeUndefined();
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(false);
    runtime.hubSecrets = true;
    // Rewritten once, keeping its token, then current.
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(true);
    expect(runtime.credentials.get('agent-1')).toMatchObject({
      token: 'swlr_1',
      controllerId: 'controller-1',
    });
    expect(await ensureRelayCredentials('agent-1', null, deps)).toBe(false);
  });
});
