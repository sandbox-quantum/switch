import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import {
  bedrockLoginCredential,
  generateSealingKeyPair,
  providerRuntimeIds,
  providerUnsupportedReason,
  sealProviderLogin,
} from '@switch-console/agent-providers';
import type { ProviderReadiness } from '@switch-console/agent-providers';
import { vertexCredentialFixture, writeNodeCli } from '@switch-console/agent-providers/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { ControllerApiError } from './api';
import type { LoginCheck, LoginVerdict } from './box/login-check';
import type { RestState } from './box/rest';
import { NEWER_CONFIG_DETAIL } from './config-problems';
import { type LogFields, type Logger, silentLogger } from './log';
import { withInstallBinDirs } from './login-path';
import { BOX_PROVIDERS, offeredOnBox, providersFor } from './providers';
import { type AgentObservation, emptyObservation } from './runtime';
import {
  type AgentAssignment,
  PROVIDERS as REGISTERED_PROVIDERS,
  type ProviderStatus,
  type SealedLoginResponse,
  statusReportSchema,
} from './schemas';
import { type GivenLogin, SealedLogins } from './sealed-logins';
import { localPieceStore } from './skill-delivery';
import {
  awakeSessions,
  loginRejected,
  mapAgentProcess,
  noSessionMidTurn,
  MISSING_PROVIDER_TTL_MS,
  PathProviderLocator,
  PROVIDER_TTL_MS,
  providerStatusFrom,
  ProviderStatuses,
  StatusCollector,
  reportFingerprint,
  sessionChangeEntries,
  sessionsSent,
  statusFingerprint,
  toolStatuses,
  sessionStateOf,
  STALE_SLACK_MS,
  unusableLoginMessage,
} from './status';
import { type AgentRow, ControllerStore } from './store';
import { FakeLocator, FakeRuntime } from './testing/fake-runtime';

const NOW = Date.parse('2026-01-01T12:00:00Z');

function entry(overrides: Partial<AgentAssignment> = {}): AgentAssignment {
  return {
    agent_id: 'agent-1',
    revision: 2,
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

function row(overrides: Partial<AgentRow> = {}): AgentRow {
  return {
    agentId: 'agent-1',
    appliedRevision: 2,
    changedAt: '2026-01-01T11:00:00Z',
    failure: null,
    ...overrides,
  };
}

function health(state: string, detail: string | null = null, current = true) {
  return {
    state,
    detail,
    since: '2026-01-01T11:30:00Z',
    placements: { 'session-b': 'room-1', 'session-a': 'room-2' },
    pid: 99,
    updatedAt: '2026-01-01T11:30:00Z',
    current,
  } as AgentObservation['health'];
}

function observed(overrides: Partial<AgentObservation>): AgentObservation {
  return { ...emptyObservation(), ...overrides };
}

function map(
  observation: AgentObservation,
  rowValue: AgentRow | null = row(),
  assigned = entry(),
  relayAttached = true
) {
  return mapAgentProcess({
    assignment: assigned,
    row: rowValue,
    observation,
    relayAttached,
    nowMs: NOW,
  });
}

describe('mapAgentProcess', () => {
  it('reports attached only while the agent’s events flow through the relay to its watcher', () => {
    const live = observed({ alive: true, health: health('connected') });
    expect(map(live, row(), entry(), false)).toMatchObject({ process: 'running', attached: false });
    expect(map(live, row(), entry(), true)).toMatchObject({ process: 'running', attached: true });
  });

  it('maps a live watcher’s health to the contract’s process states', () => {
    expect(map(observed({ alive: true, health: health('connected') }))).toEqual({
      process: 'running',
      attached: true,
      since: '2026-01-01T11:30:00Z',
    });
    expect(map(observed({ alive: true, health: health('connecting') }))).toMatchObject({
      process: 'starting',
      attached: false,
    });
    expect(
      map(observed({ alive: true, health: health('disconnected', 'HTTP 502') }))
    ).toMatchObject({
      process: 'running',
      attached: false,
      detail: "Reconnecting to the controller's relay: HTTP 502",
    });
    expect(map(observed({ alive: true, health: health('disabled') }))).toMatchObject({
      process: 'stopping',
    });
    expect(map(observed({ alive: true, health: health('taken-over') }))).toMatchObject({
      process: 'stopping',
    });
  });

  it('reports an agent left running under a config only a newer Switch reads as running, and why', () => {
    const left = row({
      failure: { revision: entry().revision, reason: 'internal', detail: NEWER_CONFIG_DETAIL },
    });
    expect(map(observed({ alive: true, health: health('connected') }), left)).toMatchObject({
      process: 'running',
      reason: 'internal',
      detail: NEWER_CONFIG_DETAIL,
    });
  });

  it('reports an agent running on its last settings, its new ones too large, as running and why', () => {
    const tooLarge = row({
      failure: { revision: entry().revision, reason: 'config_too_large', detail: 'Too large.' },
    });
    expect(map(observed({ alive: true, health: health('connected') }), tooLarge)).toEqual({
      process: 'running',
      attached: true,
      since: '2026-01-01T11:30:00Z',
      reason: 'config_too_large',
      detail: 'Too large.',
    });
    // Down, it is failed, as any agent that couldn't start.
    expect(map(observed({ alive: false }), tooLarge)).toMatchObject({
      process: 'failed',
      reason: 'config_too_large',
    });
  });

  it('says why a running agent host could not start a session, until one starts', () => {
    const failing = (kind: 'no_login' | 'setup') =>
      observed({
        alive: true,
        health: {
          ...health('connected')!,
          startFailure: {
            kind,
            detail: 'Pi names models provider/model; eu.anthropic.claude-sonnet-5 is not one.',
            at: '2026-01-01T11:40:00Z',
          },
        },
      });
    expect(map(failing('setup'))).toEqual({
      process: 'running',
      attached: true,
      since: '2026-01-01T11:30:00Z',
      reason: 'internal',
      detail: 'Pi names models provider/model; eu.anthropic.claude-sonnet-5 is not one.',
    });
    expect(map(failing('no_login'))).toMatchObject({
      process: 'running',
      reason: 'provider_login_missing',
    });
    // Once none stands, the agent host reports no failure and neither does the controller.
    expect(map(observed({ alive: true, health: health('connected') }))).not.toHaveProperty(
      'reason'
    );
  });

  it('reads a health file left by a dead process as nothing', () => {
    expect(map(observed({ alive: true, health: health('connected', null, false) }))).toMatchObject({
      process: 'starting',
    });
  });

  it('reports a live watcher being turned off as stopping', () => {
    expect(
      map(
        observed({
          alive: true,
          health: health('connected'),
          flags: { enabled: false, spawn: false },
        })
      ).process
    ).toBe('stopping');
    expect(
      map(
        observed({ alive: true, health: health('connected') }),
        row(),
        entry({ desired_state: 'stopped' })
      ).process
    ).toBe('stopping');
  });

  it('reports a stopped watcher as stopped', () => {
    expect(
      map(
        observed({ health: health('disabled', null, false) }),
        row(),
        entry({ desired_state: 'stopped' })
      )
    ).toEqual({ process: 'stopped', attached: false });
  });

  it('reports an agent never applied as pending', () => {
    expect(map(observed({}), null).process).toBe('pending');
    expect(map(observed({}), row({ appliedRevision: 1 })).process).toBe('pending');
  });

  it('reports a recorded failure with its reason and detail', () => {
    expect(map(observed({ failure: 'Shared SDK host exited with code 1.' }))).toMatchObject({
      process: 'failed',
      reason: 'internal',
      detail: 'Shared SDK host exited with code 1.',
    });
    expect(
      map(observed({ failure: 'Switch rejected the agent credentials (HTTP 401)' }))
    ).toMatchObject({ process: 'failed', reason: 'invalid_credential' });
    expect(
      map(
        observed({}),
        row({ failure: { revision: 2, reason: 'provider_not_installed', detail: 'no' } })
      )
    ).toMatchObject({ process: 'failed', reason: 'provider_not_installed' });
    expect(
      map(observed({ takenOver: { at: 'x', reason: 'Console on laptop', connectionId: 'c' } }))
    ).toMatchObject({ process: 'failed', reason: 'taken_over' });
  });

  it('gives a fresh launch time to come up before calling it crashed', () => {
    expect(map(observed({}), row({ changedAt: new Date(NOW - 5_000).toISOString() })).process).toBe(
      'starting'
    );
    expect(map(observed({}))).toMatchObject({ process: 'crashed', reason: 'internal' });
  });
});

describe('noSessionMidTurn', () => {
  const reporting = (busy: string[] | undefined, current = true) =>
    observed({ alive: true, health: { ...health('connected', null, current)!, busy } });

  it('holds while an agent host reports a session mid-turn, however many sit idle', () => {
    expect(noSessionMidTurn([reporting([])])).toBe(true);
    expect(noSessionMidTurn([reporting([]), reporting(['session-a'])])).toBe(false);
  });

  it('holds while an agent host too old to report busy sessions has any session', () => {
    expect(noSessionMidTurn([reporting(undefined)])).toBe(false);
    const empty = reporting(undefined);
    empty.health!.placements = {};
    expect(noSessionMidTurn([empty])).toBe(true);
  });

  it('counts no session for an agent host not running or whose report is not its own', () => {
    expect(noSessionMidTurn([reporting(['session-a'], false)])).toBe(true);
    expect(
      noSessionMidTurn([
        observed({ alive: false, health: { ...health('connected')!, busy: ['x'] } }),
      ])
    ).toBe(true);
    expect(noSessionMidTurn([emptyObservation(), observed({ alive: true })])).toBe(true);
    expect(noSessionMidTurn([])).toBe(true);
  });
});

describe('providerStatusFrom', () => {
  const at = '2026-01-01T00:00:00Z';
  const located = { path: '/usr/bin/claude', version: '2.0.0', versionProblem: null };
  const readiness = (status: 'authenticated' | 'unauthenticated' | 'unconfigured' | 'unknown') => ({
    status,
    message: '',
    models: [],
  });

  it('says when signing in would not fix the login, and only then', () => {
    const pinned = {
      status: 'unauthenticated' as const,
      message: 'An administrator pins where Codex keeps logins.',
      models: [],
      loginHelps: false,
    };
    expect(providerStatusFrom('codex', located, pinned, at)).toMatchObject({
      auth: 'missing',
      auth_problem: 'An administrator pins where Codex keeps logins.',
      login_helps: false,
    });
    expect(
      providerStatusFrom('codex', located, readiness('unauthenticated'), at)
    ).not.toHaveProperty('login_helps');
    expect(
      providerStatusFrom('codex', located, { ...pinned, status: 'unknown' as const }, at)
    ).toMatchObject({ auth: 'unknown', login_helps: false });
  });

  it('says what a signed-in check warns of beside "signed in", and says nothing for a plain one', () => {
    const warning = 'Kiro uses the login stored on this device instead of the KIRO_API_KEY.';
    expect(
      providerStatusFrom(
        'kiro',
        located,
        { status: 'authenticated', message: warning, models: [], warning },
        at
      )
    ).toMatchObject({ auth: 'ok', auth_source: 'local', auth_problem: warning });
    expect(
      providerStatusFrom(
        'kiro',
        located,
        { status: 'authenticated', message: 'Signed in to Kiro CLI.', models: [] },
        at
      )
    ).not.toHaveProperty('auth_problem');
  });

  it('maps a missing CLI and each readiness answer', () => {
    expect(providerStatusFrom('claude', null, null, at)).toMatchObject({
      installed: false,
      auth: 'unknown',
      reason: 'provider_not_installed',
    });
    expect(providerStatusFrom('claude', located, readiness('authenticated'), at)).toEqual({
      provider: 'claude',
      installed: true,
      version: '2.0.0',
      auth: 'ok',
      auth_source: 'local',
      checked_at: at,
    });
    expect(providerStatusFrom('claude', located, readiness('unauthenticated'), at)).toMatchObject({
      auth: 'missing',
      reason: 'provider_login_missing',
    });
    expect(providerStatusFrom('claude', located, readiness('unconfigured'), at)).toMatchObject({
      auth: 'missing',
    });
    expect(providerStatusFrom('claude', located, readiness('unknown'), at)).toMatchObject({
      auth: 'unknown',
      auth_source: null,
    });
    expect(
      providerStatusFrom(
        'copilot',
        located,
        { status: 'unconfirmed', message: 'Its token is in the keychain.', models: [] },
        at
      )
    ).toEqual({
      provider: 'copilot',
      installed: true,
      version: '2.0.0',
      auth: 'unconfirmed',
      auth_source: null,
      auth_problem: 'Its token is in the keychain.',
      checked_at: at,
    });
    expect(
      providerStatusFrom(
        'claude',
        located,
        { status: 'unknown', message: 'Claude Code may be too old.', models: [] },
        at
      )
    ).toMatchObject({ auth: 'unknown', auth_problem: 'Claude Code may be too old.' });
    expect(providerStatusFrom('claude', located, null, at)).toMatchObject({
      auth: 'unknown',
      reason: 'internal',
    });
  });
});

// Every provider the controller runs is checked, whatever their number.
const PROVIDERS = providerRuntimeIds().length;

describe('ProviderStatuses', () => {
  it('in box mode checks and reports only the box providers', async () => {
    const runtime = new FakeRuntime();
    const statuses = new ProviderStatuses({
      providers: providersFor(true),
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    await statuses.refreshStale();
    expect(
      statuses
        .snapshot()
        .map((s) => s.provider)
        .sort()
    ).toEqual([...BOX_PROVIDERS].sort());
    statuses.seed([
      {
        status: {
          provider: 'kiro',
          installed: false,
          version: null,
          auth: 'missing',
          auth_source: null,
          checked_at: new Date(NOW).toISOString(),
        },
        path: null,
      },
    ]);
    expect(statuses.snapshot().some((s) => s.provider === 'kiro')).toBe(false);
  });

  it('on a box checks and reports a flagged provider only once its server offers it', async () => {
    const runtime = new FakeRuntime();
    let serverOffers: readonly string[] | null = null;
    const statuses = new ProviderStatuses({
      providers: () => offeredOnBox(providersFor(true), serverOffers),
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    await statuses.refreshStale();
    const reported = () =>
      statuses
        .snapshot()
        .map((s) => s.provider)
        .sort();
    // The flag off (or a server that doesn't say): the GA five, as main's box.
    expect(reported()).toEqual(['antigravity', 'claude', 'codex', 'cursor', 'opencode']);
    // Nothing of a flagged provider ran: one probe each for the five.
    expect(runtime.probes).toBe(5);
    // The flag on: every box provider is checked and reported.
    serverOffers = providerRuntimeIds();
    await statuses.refreshStale();
    expect(reported()).toEqual([...BOX_PROVIDERS].sort());
    // Off again: the flagged ones drop out of the report.
    serverOffers = ['claude'];
    expect(reported()).toEqual(['antigravity', 'claude', 'codex', 'cursor', 'opencode']);
  });

  it('checks each provider at most once per TTL, and reports changes', async () => {
    let clock = NOW;
    let changes = 0;
    const runtime = new FakeRuntime();
    const locator = new FakeLocator();
    locator.missing.add('cursor');
    const statuses = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator,
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      now: () => clock,
      log: silentLogger,
      onChange: () => changes++,
    });
    expect(statuses.snapshot()).toEqual([]);
    await statuses.refreshStale();
    expect(runtime.probes).toBe(PROVIDERS - 1);
    expect(changes).toBe(PROVIDERS);
    expect(statuses.snapshot().find((s) => s.provider === 'cursor')?.installed).toBe(false);
    clock += PROVIDER_TTL_MS - STALE_SLACK_MS - 1;
    // The CLI not found was looked for again meanwhile; the others were not checked.
    await statuses.refreshStale();
    expect(runtime.probes).toBe(PROVIDERS - 1);
    clock += 1;
    await statuses.refreshStale();
    expect(runtime.probes).toBe(2 * (PROVIDERS - 1));
    expect(changes).toBe(PROVIDERS);
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    await statuses.check('claude');
    expect(changes).toBe(PROVIDERS + 1);
    expect(statuses.snapshot().find((s) => s.provider === 'claude')?.auth).toBe('missing');
  });

  it('looks again within about a minute for a CLI it did not find, checking nothing else', async () => {
    let clock = NOW;
    const runtime = new FakeRuntime();
    const locator = new FakeLocator();
    const located: string[] = [];
    const locate = locator.locate.bind(locator);
    locator.locate = (provider) => {
      located.push(provider);
      return locate(provider);
    };
    locator.missing.add('goose');
    const statuses = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator,
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      now: () => clock,
      log: silentLogger,
      onChange: () => {},
    });
    await statuses.refreshStale();
    const goose = () => statuses.snapshot().find((s) => s.provider === 'goose');
    expect(goose()?.installed).toBe(false);
    located.length = 0;
    // Swept every few seconds, as the status poll does: nothing is due yet.
    for (let at = 5_000; at < MISSING_PROVIDER_TTL_MS - STALE_SLACK_MS; at += 5_000) {
      clock = NOW + at;
      await statuses.refreshStale();
    }
    expect(located).toEqual([]);
    // Installed meanwhile: the next sweep after its check expires finds it.
    locator.missing.delete('goose');
    clock = NOW + MISSING_PROVIDER_TTL_MS - STALE_SLACK_MS;
    await statuses.refreshStale();
    expect(located).toEqual(['goose']);
    expect(MISSING_PROVIDER_TTL_MS).toBeLessThanOrEqual(65_000);
    expect(goose()).toMatchObject({ installed: true, version: '1.2.3' });
    // Found, it is checked as every other: not again before the ten-minute TTL.
    const probes = runtime.probes;
    clock += MISSING_PROVIDER_TTL_MS;
    await statuses.refreshStale();
    expect(runtime.probes).toBe(probes);
  });

  it('finds a CLI installed into ~/.local/bin created since start, on the next sweep', async () => {
    const root = mkdtempSync(join(tmpdir(), 'controller-late-bin-'));
    try {
      const home = join(root, 'home');
      const bin = join(home, '.local', 'bin');
      let clock = NOW;
      // The PATH this process was started with lacks ~/.local/bin, which does not exist yet.
      const startPath = join(root, 'usr-bin');
      const statuses = new ProviderStatuses({
        providers: ['goose'],
        box: false,
        locator: new PathProviderLocator(
          () => withInstallBinDirs(startPath, home),
          join(root, 'probe-home')
        ),
        runtime: new FakeRuntime(),
        sealed: null,
        probeCwd: root,
        now: () => clock,
        log: silentLogger,
        onChange: () => {},
      });
      await statuses.refreshStale();
      const goose = () => statuses.snapshot().find((s) => s.provider === 'goose');
      expect(goose()?.installed).toBe(false);
      mkdirSync(bin, { recursive: true });
      await writeNodeCli(bin, 'goose', 'console.log("1.62.0")');
      clock = NOW + MISSING_PROVIDER_TTL_MS - STALE_SLACK_MS;
      await statuses.refreshStale();
      expect(goose()).toMatchObject({ installed: true, version: '1.62.0' });
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it('checks again on a sweep that runs a moment before the ten minutes are up', async () => {
    let clock = NOW;
    const runtime = new FakeRuntime();
    const statuses = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      now: () => clock,
      log: silentLogger,
      onChange: () => {},
    });
    await statuses.refreshStale();
    expect(runtime.probes).toBe(PROVIDERS);
    // A ten-minute timer that fires a second early still finds every check due.
    clock += PROVIDER_TTL_MS - 1_000;
    await statuses.refreshStale();
    expect(runtime.probes).toBe(2 * PROVIDERS);
  });

  it('says where each checked CLI was found, for the recheck log', async () => {
    const locator = new FakeLocator();
    locator.missing.add('cursor');
    const statuses = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator,
      runtime: new FakeRuntime(),
      sealed: null,
      probeCwd: '/tmp',
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    expect(statuses.locations()).toEqual({});
    await statuses.check('codex');
    await statuses.check('cursor');
    expect(statuses.locations()).toEqual({ codex: '/usr/bin/codex', cursor: 'not found' });
  });
});

describe('ProviderStatuses trying a login with a test prompt', () => {
  function build(answer: () => ProviderReadiness | null, provider = 'claude') {
    const runtime = new FakeRuntime();
    const tried: string[] = [];
    let clock = 0;
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      verify: (name) => {
        if (name !== provider) return null;
        tried.push(name);
        return Promise.resolve(answer());
      },
      now: () => clock,
      log: silentLogger,
      onChange: () => {},
    });
    return { providers, tried, runtime, later: (ms: number) => (clock += ms) };
  }
  const works: ProviderReadiness = { status: 'authenticated', message: 'OK', models: [] };
  const fails: ProviderReadiness = {
    status: 'unauthenticated',
    message: 'Claude Code is signed in but could not answer a test prompt ("Invalid API key").',
    models: [],
  };

  it('reports a login that is there but cannot answer as missing, saying why', async () => {
    const { providers } = build(() => fails);
    expect(await providers.check('claude', { verify: true })).toMatchObject({
      auth: 'missing',
      reason: 'provider_login_missing',
      auth_problem: fails.message,
    });
  });

  it('tries Claude’s login on the first check after start, never on a periodic check while it works, and once each time a login is given or rechecked', async () => {
    const { providers, tried, later } = build(() => works);
    expect((await providers.check('claude')).auth).toBe('ok');
    expect(tried).toHaveLength(1);
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(tried).toHaveLength(1);
    await providers.check('claude', { verify: true });
    expect(tried).toHaveLength(2);
    await providers.check('claude', { verify: true });
    expect(tried).toHaveLength(3);
  });

  it('tries a refused Claude login again on each periodic check until it works, as before the flagged providers', async () => {
    let answer = fails;
    const { providers, tried, later } = build(() => answer);
    expect(await providers.check('claude')).toMatchObject({
      auth: 'missing',
      auth_problem: fails.message,
    });
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(providers.snapshot().find((s) => s.provider === 'claude')?.auth).toBe('missing');
    expect(tried).toHaveLength(2);
    // Fixed meanwhile (signed in again with the same account): the next periodic check finds it.
    answer = works;
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(providers.snapshot().find((s) => s.provider === 'claude')?.auth).toBe('ok');
    expect(tried).toHaveLength(3);
    // Known to work: not tried again.
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(tried).toHaveLength(3);
  });

  it('does not try Claude’s login on start when Console already found it working', async () => {
    const { providers, tried, later } = build(() => works);
    providers.seed([
      {
        status: {
          provider: 'claude',
          installed: true,
          version: '2.0.0',
          auth: 'ok',
          auth_source: 'local',
          checked_at: new Date(0).toISOString(),
        },
        path: '/usr/local/bin/claude',
      },
    ]);
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(tried).toHaveLength(0);
  });

  it('tries no other provider’s login on start or on periodic checks', async () => {
    const { providers, tried, later } = build(() => works, 'goose');
    expect((await providers.check('goose')).auth).toBe('ok');
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(tried).toHaveLength(0);
    await providers.check('goose', { verify: true });
    expect(tried).toHaveLength(1);
  });

  it('never tries one with verify: false, so its own sign-in check is the whole answer', async () => {
    const { providers, tried } = build(() => fails);
    expect((await providers.check('claude', { verify: false })).auth).toBe('ok');
    expect(tried).toHaveLength(0);
  });

  it('takes a CLI’s own word that it signed in until its next check says otherwise', async () => {
    const { providers, runtime } = build(() => fails);
    expect((await providers.check('claude', { verify: false })).auth).toBe('ok');
    expect(providers.signedInByItsCli('claude')).toMatchObject({
      auth: 'ok',
      auth_source: 'local',
    });
    expect(providers.snapshot().find((s) => s.provider === 'claude')?.auth).toBe('ok');
    // Fresh: starting an agent on it asks for its given login without checking again.
    const probes = runtime.probes;
    await providers.givenLogin('claude');
    expect(runtime.probes).toBe(probes);
    // The check behind it replaces it.
    expect((await providers.check('claude', { verify: true })).auth).toBe('missing');
  });

  // A provider tried only when a login is given or rechecked (every one but Claude Code).
  it('keeps a refused login refused on periodic checks, without trying it again, until a recheck', async () => {
    let answer = fails;
    const { providers, tried, later } = build(() => answer, 'goose');
    expect((await providers.check('goose', { verify: true })).auth).toBe('missing');
    later(PROVIDER_TTL_MS);
    await providers.refreshStale();
    expect(providers.snapshot().find((s) => s.provider === 'goose')).toMatchObject({
      auth: 'missing',
      auth_problem: fails.message,
    });
    expect(tried).toHaveLength(1);
    answer = works;
    expect((await providers.check('goose', { verify: true })).auth).toBe('ok');
    expect(tried).toHaveLength(2);
  });

  it('drops the verdict once the CLI’s own check says something else', async () => {
    const { providers, runtime } = build(() => fails, 'goose');
    await providers.check('goose', { verify: true });
    runtime.readiness = {
      status: 'authenticated',
      message: 'Signed in with another login.',
      models: [],
    };
    expect((await providers.check('goose')).auth).toBe('ok');
  });

  it('shows a test that could not tell once, without keeping it', async () => {
    const { providers } = build(
      () => ({ status: 'unknown', message: 'Timed out.', models: [] }),
      'goose'
    );
    expect(await providers.check('goose', { verify: true })).toMatchObject({
      auth: 'unknown',
      auth_problem: 'Timed out.',
    });
    expect((await providers.check('goose')).auth).toBe('ok');
  });

  it('keeps what the CLI’s check said when the provider has nothing to try', async () => {
    const { providers, tried } = build(() => null);
    expect((await providers.check('claude', { verify: true })).auth).toBe('ok');
    expect(tried).toHaveLength(1);
  });

  describe('a login the CLI’s check cannot read (an OS keychain)', () => {
    const keychain: ProviderReadiness = {
      status: 'unconfirmed',
      message: 'Signed in, with its token in the system keychain.',
      models: [],
    };

    it('is reported as unconfirmed, never signed in, until a recheck tries it', async () => {
      const { providers, runtime, tried } = build(() => works, 'copilot');
      runtime.readiness = keychain;
      expect(await providers.check('copilot')).toMatchObject({
        auth: 'unconfirmed',
        auth_source: null,
        auth_problem: keychain.message,
      });
      expect(tried).toHaveLength(0);
      expect(await providers.check('copilot', { verify: true })).toMatchObject({
        auth: 'ok',
        auth_source: 'local',
      });
      expect(tried).toHaveLength(1);
    });

    it('stays confirmed on periodic checks once a recheck found it works', async () => {
      const { providers, runtime, later } = build(() => works, 'copilot');
      runtime.readiness = keychain;
      await providers.check('copilot', { verify: true });
      later(PROVIDER_TTL_MS);
      await providers.refreshStale();
      expect(providers.snapshot().find((s) => s.provider === 'copilot')?.auth).toBe('ok');
    });

    it('is reported as not working when the recheck is refused', async () => {
      const { providers, runtime } = build(() => fails, 'copilot');
      runtime.readiness = keychain;
      expect((await providers.check('copilot', { verify: true })).auth).toBe('missing');
    });
  });
});

describe('ProviderStatuses taking checks made before it started', () => {
  function statuses(clock: () => number) {
    const runtime = new FakeRuntime();
    let changes = 0;
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: '/tmp',
      now: clock,
      log: silentLogger,
      onChange: () => changes++,
    });
    return { providers, runtime, changes: () => changes };
  }

  function seeded(
    provider: string,
    auth: 'ok' | 'missing',
    at: number,
    installed = true
  ): { status: ProviderStatus; path: string | null } {
    return {
      status: {
        provider,
        installed,
        version: installed ? '1.0.0' : null,
        auth: installed ? auth : 'unknown',
        auth_source: installed && auth === 'ok' ? 'local' : null,
        checked_at: new Date(at).toISOString(),
      },
      path: installed ? `/bin/${provider}` : null,
    };
  }

  it('reports a provider signed in on its own, or not installed, without checking it again', async () => {
    const { providers, runtime, changes } = statuses(() => NOW);
    providers.seed([seeded('claude', 'ok', NOW - 1_000), seeded('cursor', 'ok', NOW, false)]);
    expect(changes()).toBe(1);
    expect(providers.snapshot().map((status) => [status.provider, status.auth])).toEqual([
      ['claude', 'ok'],
      ['cursor', 'unknown'],
    ]);
    await providers.refreshStale();
    // Every provider but the two seeded is checked here.
    expect(runtime.probes).toBe(PROVIDERS - 2);
    expect(await providers.binaryPath('claude')).toBe('/bin/claude');
  });

  it('checks for itself what a login given to the machine could change, and what is stale', async () => {
    const { providers, changes } = statuses(() => NOW);
    providers.seed([
      seeded('codex', 'missing', NOW),
      seeded('claude', 'ok', NOW - PROVIDER_TTL_MS),
    ]);
    expect(changes()).toBe(0);
    expect(providers.snapshot()).toEqual([]);
  });

  it('leaves a provider it has already checked as it found it', async () => {
    const { providers } = statuses(() => NOW);
    await providers.check('claude');
    const own = providers.snapshot().find((status) => status.provider === 'claude');
    providers.seed([seeded('claude', 'ok', NOW + 5)]);
    expect(providers.snapshot().find((status) => status.provider === 'claude')).toEqual(own);
  });
});

describe('ProviderStatuses with logins given to the machine', () => {
  const keys = generateSealingKeyPair();
  let answer: SealedLoginResponse | null;
  let reachable: boolean;
  let refusal: Error | null = null;

  function sealedAnswer(
    credential: string,
    revision = 1,
    kind: 'setup-token' | 'vertex' | 'auth-json' | 'api-key' | 'bedrock' = 'setup-token',
    provider: 'claude' | 'codex' | 'opencode' | 'antigravity' = 'claude'
  ): SealedLoginResponse {
    return {
      provider,
      revision,
      sealed: sealProviderLogin({
        publicKey: keys.publicKey,
        controllerId: 'controller-1',
        provider,
        login: { kind, credential },
      }),
    };
  }

  function statusesFor(
    box: boolean,
    runtime: FakeRuntime,
    checkLogin?: LoginCheck,
    usable?: (login: GivenLogin) => boolean,
    log: Logger = silentLogger
  ) {
    return new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box,
      locator: new FakeLocator(),
      runtime,
      checkLogin,
      ...(usable ? { usable } : {}),
      sealed: new SealedLogins({
        client: {
          sealedLogin: async () => {
            if (!reachable) throw new Error('Switch is unreachable');
            if (refusal) throw refusal;
            return answer;
          },
        },
        keys,
        controllerId: 'controller-1',
      }),
      probeCwd: '/tmp',
      now: () => NOW,
      log,
      onChange: () => {},
    });
  }

  /** As on a desktop or self-installed machine: box mode off. */
  const build = (...args: Parameters<typeof buildBox>) => statusesFor(false, ...args);
  /** As in a box: box mode on. */
  function buildBox(
    runtime: FakeRuntime,
    checkLogin?: LoginCheck,
    usable?: (login: GivenLogin) => boolean,
    log: Logger = silentLogger
  ) {
    return statusesFor(true, runtime, checkLogin, usable, log);
  }

  beforeEach(() => {
    answer = null;
    reachable = true;
    refusal = null;
  });

  describe('a login kept on the box (Cursor, Antigravity)', () => {
    it.each(['cursor', 'antigravity'] as const)(
      'reports what %s’s own check said, not that no login was given',
      async (provider) => {
        const runtime = new FakeRuntime();
        runtime.readiness = { status: 'unknown', message: 'Could not verify.', models: [] };
        const statuses = buildBox(runtime);
        expect(await statuses.check(provider, { verify: true })).toMatchObject({
          auth: 'unknown',
          auth_source: null,
          auth_problem: 'Could not verify.',
        });
        expect(statuses.loginProblem(provider)).toBeNull();
      }
    );

    it.each(['unknown', 'a throw'] as const)(
      'stays on a working Google sign-in when its check can’t tell (%s), beside a given Vertex AI login',
      async (how) => {
        const runtime = new FakeRuntime();
        answer = sealedAnswer(vertexCredentialFixture(), 5, 'vertex', 'antigravity');
        const statuses = buildBox(runtime, async () => 'ok');
        expect(await statuses.check('antigravity', { verify: true })).toMatchObject({
          auth: 'ok',
          auth_source: 'local',
        });
        expect(await statuses.givenLogin('antigravity')).toBeNull();
        if (how === 'unknown')
          runtime.readiness = { status: 'unknown', message: 'agy timed out.', models: [] };
        else
          runtime.probe = async (_provider, _path, _cwd, login) => {
            if (login) return runtime.loginReadiness;
            throw new Error('agy hung');
          };
        // Not moved onto the given login (a restart onto the gateway, and back at the next check).
        expect(await statuses.check('antigravity')).toMatchObject({
          auth: 'ok',
          auth_source: 'local',
        });
        const probes = runtime.probes;
        expect(await statuses.givenLogin('antigravity')).toBeNull();
        // Asked again before its next use, as nothing was confirmed.
        if (how === 'unknown') expect(runtime.probes).toBe(probes + 1);
        // Once its check says it is signed out, the given login is what agents use.
        runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
        delete (runtime as { probe?: unknown }).probe;
        expect(await statuses.check('antigravity', { verify: true })).toMatchObject({
          auth: 'ok',
          auth_source: 'sealed',
        });
        expect(await statuses.givenLogin('antigravity')).toMatchObject({ kind: 'vertex' });
      }
    );

    it('still says no login was given for a provider the box fronts, and off a box', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      const notGiven = (provider: string) => ({
        code: 'provider_login_missing',
        message: `No ${provider} login has been given to this machine.`,
      });
      const box = buildBox(runtime);
      await box.check('claude');
      expect(box.loginProblem('claude')).toEqual(notGiven('claude'));
      const desktop = build(runtime);
      await desktop.check('cursor');
      expect(desktop.loginProblem('cursor')).toEqual(notGiven('cursor'));
    });
  });

  describe('signing in on Switch Cloud', () => {
    it('says to sign in from Switch Console, not with a command nobody can run there', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = {
        status: 'unauthenticated',
        message: 'Run claude auth login on this device to sign in.',
        models: [],
      };
      expect((await buildBox(runtime).check('claude')).auth_problem).toBe(
        'Sign in from Settings → AI providers.'
      );
      expect((await build(runtime).check('claude')).auth_problem).not.toContain('Switch Console');
    });

    it('says a provider given no login is not signed in, even when its own check could not tell', async () => {
      // Codex on a fresh box: its own check ran out of time, or ran before the launcher linked.
      const runtime = new FakeRuntime();
      runtime.readiness = {
        status: 'unknown',
        message: "Could not check Codex's sign-in: the check ran out of its 20 seconds.",
        models: [],
        loginHelps: false,
      };
      const notSignedIn = {
        auth: 'missing',
        auth_source: null,
        reason: 'provider_login_missing',
        auth_problem: 'Sign in from Settings → AI providers.',
      };
      const timedOut = await buildBox(runtime).check('codex');
      expect(timedOut).toMatchObject(notSignedIn);
      expect(timedOut.login_helps).toBeUndefined();
      runtime.readiness = {
        status: 'unknown',
        message: 'The sign-in check did not run (launcher_lost).',
        models: [],
      };
      expect(await buildBox(runtime).check('codex')).toMatchObject(notSignedIn);
      // Off a box its own check is the answer, as before.
      expect((await build(runtime).check('codex')).auth).toBe('unknown');
      // So it is for a sign-in the box keeps itself (Cursor's).
      expect((await buildBox(runtime).check('cursor')).auth).toBe('unknown');
    });

    it('says a given login refused on its first check is not accepted, not expired, whatever the refusal', async () => {
      // A model the CLI won't run (Cline's catalogue) is a refusal too, not a sign-in that expired.
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      runtime.loginReadiness = {
        status: 'unconfigured',
        message: "Cline doesn't run gemini-2.5-flash for gemini.",
        models: [],
        loginHelps: false,
      };
      answer = sealedAnswer('sk-ant-given', 1, 'api-key', 'claude');
      const statuses = buildBox(runtime);
      const refused =
        "The claude login given to this machine was not accepted: Cline doesn't run gemini-2.5-flash for gemini.";
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'missing',
        auth_source: 'sealed',
        reason: 'provider_login_missing',
        auth_problem: refused,
      });
      expect(statuses.loginProblem('claude')).toEqual({ code: 'login_rejected', message: refused });
      // Expired only once it signed in here.
      answer = sealedAnswer('sk-ant-given', 2, 'api-key', 'claude');
      runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
      expect(await statuses.check('claude', { verify: true })).toMatchObject({ auth: 'ok' });
      runtime.loginReadiness = { status: 'unconfigured', message: 'No such model.', models: [] };
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'expired',
        reason: 'provider_login_expired',
      });
    });

    it('tries a given login with a real request when it is given or rechecked, not on a periodic check', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer('sk-ant-given', 1, 'api-key', 'claude');
      const statuses = buildBox(runtime);
      await statuses.check('claude', { verify: true });
      await statuses.check('claude');
      expect(runtime.loginProbeVerifies).toEqual([true, false]);
    });

    it('keeps a given login its test refused as not accepted on periodic checks, until a new one is given', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      runtime.loginReadiness = {
        status: 'unauthenticated',
        message: 'Claude Code could not answer a test prompt ("Invalid API key").',
        models: [],
      };
      answer = sealedAnswer('sk-ant-bad', 1, 'api-key', 'claude');
      const statuses = build(runtime);
      const refused =
        'The claude login given to this machine was not accepted: Claude Code could not answer a test prompt ("Invalid API key").';
      // Never signed in here: not accepted, not expired.
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'missing',
        auth_source: 'sealed',
        reason: 'provider_login_missing',
        auth_problem: refused,
      });
      // What the provider.login operation fails with, which the give form takes as refused.
      expect(statuses.loginProblem('claude')).toEqual({ code: 'login_rejected', message: refused });
      // The CLI's own check takes the key as given.
      runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
      expect(await statuses.check('claude')).toMatchObject({
        auth: 'missing',
        auth_problem: refused,
      });
      expect(await statuses.givenLogin('claude')).toBeNull();
      answer = sealedAnswer('sk-ant-good', 2, 'api-key', 'claude');
      expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
      expect(runtime.loginProbeVerifies).toEqual([true, false, false]);
    });

    it('checks a login again for real when an agent’s turn is refused, once per refusal and not too often', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer('sk-ant-given', 1, 'api-key', 'claude');
      const statuses = buildBox(runtime);
      const settle = () => new Promise((resolve) => setTimeout(resolve, 20));
      statuses.signInRefused('agent-1', 'claude', '2026-12-08T10:00:00Z');
      statuses.signInRefused('agent-1', 'claude', '2026-12-08T10:00:00Z');
      await settle();
      expect(runtime.loginProbeVerifies).toEqual([true]);
      // Another refusal within the gap: the check just made stands.
      statuses.signInRefused('agent-2', 'claude', '2026-12-08T10:01:00Z');
      await settle();
      expect(runtime.loginProbeVerifies).toEqual([true]);
    });
  });

  describe('a login this machine cannot use (the provider gateway cannot front it)', () => {
    // As the box controller wires it with the gateway on: only gateway-backed logins.
    const gatewayOnly = (login: GivenLogin) =>
      !(login.provider === 'codex' && login.kind === 'auth-json');
    const codexSignIn = JSON.stringify({ tokens: { access_token: 'given-codex-sign-in' } });

    it('refuses a Codex sign-in file holding no ChatGPT sign-in at once, saying why and what to give instead', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer(codexSignIn, 2, 'auth-json', 'codex');
      const statuses = buildBox(runtime, undefined, gatewayOnly);
      const message =
        'Switch Cloud uses a Codex sign-in file only when it holds a ChatGPT sign-in (from `codex login`). Sign Codex in with the browser, or add an OpenAI API key.';
      expect(await statuses.check('codex', { verify: true })).toMatchObject({
        auth: 'missing',
        auth_source: 'sealed',
        reason: 'provider_login_missing',
        auth_problem: message,
      });
      // What the provider.login operation fails with, so main's Console shows it as is.
      expect(statuses.loginProblem('codex')).toEqual({ code: 'provider_login_missing', message });
      expect(await statuses.givenLogin('codex')).toBeNull();
      // Never handed to the CLI, not even for a sign-in check.
      expect(runtime.loginProbes).toEqual([]);
    });

    it('with box mode off, asks no one whether it can use a login, and checks it as before', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer(codexSignIn, 2, 'auth-json', 'codex');
      let asked = 0;
      const statuses = build(runtime, undefined, (login) => {
        asked++;
        return gatewayOnly(login);
      });
      await statuses.check('codex', { verify: true });
      expect(asked).toBe(0);
      expect(statuses.loginProblem('codex')?.code).not.toBe('provider_login_missing');
      expect(runtime.loginProbes.map((login) => login.kind)).toEqual(['auth-json']);
    });

    it('names only the kind of login, never any part of it, in the problem, the status or the logs', async () => {
      const marker = 'MARKER-7f3a-never-shown';
      const lines: string[] = [];
      const capture = (level: string) => (message: string, fields?: LogFields) =>
        lines.push(`${level} ${message} ${JSON.stringify(fields ?? {})}`);
      const log: Logger = {
        debug: capture('debug'),
        info: capture('info'),
        warn: capture('warn'),
        error: capture('error'),
      };
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer(
        JSON.stringify({ tokens: { access_token: marker } }),
        3,
        'auth-json',
        'codex'
      );
      const statuses = buildBox(runtime, undefined, gatewayOnly, log);
      const status = await statuses.check('codex', { verify: true });
      const problem = statuses.loginProblem('codex');
      expect(problem?.message).toContain(
        'a Codex sign-in file only when it holds a ChatGPT sign-in'
      );
      expect(problem?.message).not.toContain('cloud machine');
      expect(JSON.stringify(status)).not.toContain(marker);
      expect(JSON.stringify(problem)).not.toContain(marker);
      expect(lines.join('\n')).not.toContain(marker);
    });

    it('still uses a login it can use', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer('sk-given-openai', 1, 'api-key', 'codex');
      const statuses = buildBox(runtime, undefined, gatewayOnly);
      expect(await statuses.check('codex')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
      expect(statuses.loginProblem('codex')).toBeNull();
    });

    it('checks every login as before where nothing says which it can use (gateway off)', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer(codexSignIn, 2, 'auth-json', 'codex');
      const statuses = build(runtime);
      await statuses.check('codex');
      expect(runtime.loginProbes.map((login) => login.kind)).toEqual(['auth-json']);
    });

    it('says what to give instead for each kind it can refuse, with nothing of the login', () => {
      expect(unusableLoginMessage({ provider: 'claude', kind: 'vertex', credential: '' })).toMatch(
        /can't use Vertex AI in this login's region/
      );
      expect(
        unusableLoginMessage({ provider: 'codex', kind: 'auth-json', credential: '' })
      ).toMatch(/add an OpenAI API key/);
      expect(
        unusableLoginMessage({ provider: 'opencode', kind: 'auth-json', credential: '' })
      ).toMatch(/holds a ChatGPT sign-in\. Give OpenCode an OpenCode Go API key instead/);
      // On v2 the product is Switch Cloud: "cloud machine" means a v1 machine.
      for (const kind of ['auth-json', 'vertex', 'setup-token'] as const)
        for (const provider of ['codex', 'claude', 'cursor'] as const)
          expect(unusableLoginMessage({ provider, kind, credential: '' })).not.toMatch(
            /cloud machine/i
          );
    });

    it('says which Bedrock model the box won’t call, and what to give instead', () => {
      const bedrock = (model: string, region = 'eu-west-1') =>
        JSON.stringify({ v: 1, key: 'ABSK-not-a-key', region, model });
      const arn = (region: string, kind = 'application-inference-profile/abc123') =>
        `arn:aws:bedrock:${region}:111122223333:${kind}`;
      expect(
        unusableLoginMessage({
          provider: 'claude',
          kind: 'bedrock',
          credential: bedrock(arn('us-east-1')),
        })
      ).toMatch(/is in us-east-1, but the Bedrock API key is for eu-west-1/);
      expect(
        unusableLoginMessage({
          provider: 'claude',
          kind: 'bedrock',
          credential: bedrock(arn('eu-west-1', 'inference-profile/eu.anthropic.claude-opus-5-5')),
        })
      ).toMatch(/must be an application inference profile's/);
      expect(
        unusableLoginMessage({
          provider: 'goose',
          kind: 'model-key',
          credential: JSON.stringify({
            v: 1,
            provider: 'amazon-bedrock',
            key: 'ABSK-not-a-key',
            region: 'eu-west-1',
            model: arn('eu-west-1', 'provisioned-model/abc'),
          }),
        })
      ).toMatch(/must be an application inference profile's/);
      expect(
        unusableLoginMessage({
          provider: 'goose',
          kind: 'model-key',
          credential: JSON.stringify({
            v: 1,
            provider: 'amazon-bedrock',
            key: 'ABSK-not-a-key',
            region: 'eu-west-1',
            model: 'openai.gpt-5.5',
          }),
        })
      ).toMatch(/Goose calls openai\.gpt-5\.5 through Bedrock's Mantle API/);
      // A routable ARN, or a login that can't be read, gets the kind's own words.
      for (const credential of [bedrock(arn('eu-west-1')), '{not json'])
        expect(unusableLoginMessage({ provider: 'claude', kind: 'bedrock', credential })).toMatch(
          /its region isn't one the box's gateway calls/
        );
    });
  });

  describe('a login sent only to be checked (provider.check_login)', () => {
    const gatewayOnly = (login: GivenLogin) =>
      !(login.provider === 'codex' && login.kind === 'auth-json');
    const verdictOf =
      (verdict: 'ok' | 'rejected' | 'unreachable', seen: GivenLogin[] = []): LoginCheck =>
      async (login) => {
        seen.push(login);
        return verdict;
      };

    it.each(['ok', 'rejected', 'unreachable'] as const)(
      "answers the check's verdict (%s), and keeps nothing of the login",
      async (verdict) => {
        const runtime = new FakeRuntime();
        const seen: GivenLogin[] = [];
        const statuses = buildBox(runtime, verdictOf(verdict, seen), gatewayOnly);
        const candidate = sealedAnswer('sk-candidate-key-0001', 9, 'api-key', 'codex');
        expect(await statuses.checkCandidate('codex', candidate.sealed)).toEqual({ verdict });
        expect(seen.map((login) => [login.provider, login.kind, login.credential])).toEqual([
          ['codex', 'api-key', 'sk-candidate-key-0001'],
        ]);
        // Not the machine's login: nothing given, nothing in use, no CLI run with it.
        expect(await statuses.givenLogin('codex')).toBeNull();
        expect(runtime.loginProbes).toEqual([]);
      }
    );

    it('a thrown check is not checked, never ok', async () => {
      const statuses = buildBox(
        new FakeRuntime(),
        async () => {
          throw new Error('boom');
        },
        gatewayOnly
      );
      const candidate = sealedAnswer('sk-candidate-key-0001', 9, 'api-key', 'codex');
      expect(await statuses.checkCandidate('codex', candidate.sealed)).toEqual({
        verdict: 'unreachable',
      });
    });

    it("refuses a login this machine can't use without checking it, saying what to give", async () => {
      const seen: GivenLogin[] = [];
      const statuses = buildBox(new FakeRuntime(), verdictOf('ok', seen), gatewayOnly);
      const candidate = sealedAnswer('{"tokens":{}}', 9, 'auth-json', 'codex');
      expect(await statuses.checkCandidate('codex', candidate.sealed)).toEqual({
        problem: {
          code: 'provider_login_missing',
          message:
            'Switch Cloud uses a Codex sign-in file only when it holds a ChatGPT sign-in (from `codex login`). Sign Codex in with the browser, or add an OpenAI API key.',
        },
      });
      expect(seen).toEqual([]);
    });

    it('refuses what it cannot open, naming nothing of it', async () => {
      const statuses = buildBox(new FakeRuntime(), verdictOf('ok'), gatewayOnly);
      const result = await statuses.checkCandidate('codex', { alg: 'nope', MARKER: 'x' });
      expect(result).toEqual({
        problem: {
          code: 'validation_error',
          message: 'The codex login sent to be checked could not be opened.',
        },
      });
    });

    it('is not offered outside box mode, or with no check of its own', async () => {
      const candidate = sealedAnswer('sk-candidate-key-0001', 9, 'api-key', 'codex');
      for (const statuses of [
        build(new FakeRuntime(), verdictOf('ok')),
        buildBox(new FakeRuntime()),
      ])
        expect(await statuses.checkCandidate('codex', candidate.sealed)).toMatchObject({
          problem: { code: 'operation_unsupported' },
        });
    });

    it('logs only the provider and the verdict, never the key', async () => {
      const marker = 'sk-MARKER-7f3a-never-shown';
      const lines: string[] = [];
      const capture = (level: string) => (message: string, fields?: LogFields) =>
        lines.push(`${level} ${message} ${JSON.stringify(fields ?? {})}`);
      const log: Logger = {
        debug: capture('debug'),
        info: capture('info'),
        warn: capture('warn'),
        error: capture('error'),
      };
      const statuses = buildBox(new FakeRuntime(), verdictOf('rejected'), gatewayOnly, log);
      const result = await statuses.checkCandidate(
        'codex',
        sealedAnswer(marker, 9, 'api-key', 'codex').sealed
      );
      expect(JSON.stringify(result)).not.toContain(marker);
      expect(lines.join('\n')).not.toContain(marker);
      expect(lines.join('\n')).toContain('rejected');
    });
  });

  it('uses the machine’s own login first, and never asks Switch then', async () => {
    const runtime = new FakeRuntime();
    answer = sealedAnswer('sk-ant-oat-given');
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'local' });
    expect(await statuses.givenLogin('claude')).toBeNull();
    expect(runtime.loginProbes).toEqual([]);
  });

  it('uses a given login once the provider signs in with it', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    answer = sealedAnswer('sk-ant-oat-given', 3);
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect(await statuses.givenLogin('claude')).toEqual({
      status: 'connected',
      provider: 'claude',
      revision: '3',
      kind: 'setup-token',
      credential: 'sk-ant-oat-given',
    });
    expect(runtime.loginProbes.map((login) => login.credential)).toEqual(['sk-ant-oat-given']);
  });

  it('keeps what a check says a login would not fix over "no login was given"', async () => {
    const runtime = new FakeRuntime();
    const message = 'It needs a newer Node; signing in would not help.';
    runtime.readiness = { status: 'unconfigured', message, models: [], loginHelps: false };
    answer = null;
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'missing',
      auth_problem: message,
      login_helps: false,
    });
    runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    expect((await statuses.check('claude')).auth_problem).toBe(
      'No claude login has been given to this machine.'
    );
  });

  it('says beside a given login that signs in what its check warns of', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    const warning = 'It uses the key saved on this machine, not the one it was given.';
    runtime.loginReadiness = {
      status: 'authenticated',
      message: 'Signed in.',
      models: [],
      warning,
    };
    answer = sealedAnswer('sk-ant-oat-given', 3);
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'ok',
      auth_source: 'sealed',
      auth_problem: warning,
    });
    runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
    expect((await statuses.check('claude')).auth_problem).toBeUndefined();
  });

  describe('a given login that expires by itself', () => {
    /** A short-term Bedrock API key's shape, signed at `signed` for `seconds`: a placeholder, signed by nothing. */
    const shortTermKey = (signed: string, seconds: number) =>
      `bedrock-api-key-${Buffer.from(
        `bedrock.amazonaws.com/?Action=CallWithBearerToken&X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=${signed}&X-Amz-Expires=${seconds}&X-Amz-SignedHeaders=host&X-Amz-Signature=placeholder&Version=1`
      ).toString('base64')}`;
    const bedrock = (key: string) =>
      sealedAnswer(bedrockLoginCredential({ key, region: 'eu-west-1' }), 2, 'bedrock');

    it('says when a short-term Bedrock key stops working, beside "signed in"', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = bedrock(shortTermKey('20260101T080000Z', 43_200));
      const statuses = build(runtime);
      const status = await statuses.check('claude');
      expect(status).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
      expect(status.auth_problem).toContain('stops working by 2026-01-01 20:00 UTC');
      expect(status.auth_problem).toContain('Give a long-term key');
      expect(await statuses.givenLogin('claude')).not.toBeNull();
    });

    it('reads one past its expiry as expired, and gives it to no agent', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = bedrock(shortTermKey('20251231T200000Z', 43_200));
      const statuses = build(runtime);
      const status = await statuses.check('claude');
      expect(status).toMatchObject({
        auth: 'expired',
        auth_source: 'sealed',
        reason: 'provider_login_expired',
      });
      expect(status.auth_problem).toBe(
        'The claude login given to this machine has expired: its short-term Bedrock API key stopped working by 2026-01-01 08:00 UTC. Give it a new key, or a long-term one.'
      );
      expect(await statuses.givenLogin('claude')).toBeNull();
    });

    it('reads one past its expiry as expired, saying when, though its check refused it too', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      runtime.loginReadiness = {
        status: 'unauthenticated',
        message: 'Bearer Token has expired',
        models: [],
      };
      answer = bedrock(shortTermKey('20251231T200000Z', 43_200));
      const status = await build(runtime).check('claude');
      expect(status).toMatchObject({ auth: 'expired', reason: 'provider_login_expired' });
      expect(status.auth_problem).toContain('stopped working by 2026-01-01 08:00 UTC');
    });

    it('does not ask the box’s check about one past its expiry', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = bedrock(shortTermKey('20251231T200000Z', 43_200));
      const asked: string[] = [];
      const statuses = buildBox(runtime, async (login) => {
        asked.push(login.provider);
        return 'ok';
      });
      expect(await statuses.check('claude')).toMatchObject({ auth: 'expired' });
      expect(asked).toEqual([]);
    });

    it('says nothing of a long-term Bedrock key, which says no expiry', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = bedrock('ABSK-placeholder-long-term-key');
      expect((await build(runtime).check('claude')).auth_problem).toBeUndefined();
    });

    it('says when a login expires where its check learned it, and reads it expired after', async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      runtime.loginReadiness = {
        status: 'authenticated',
        message: 'Signed in.',
        models: [],
        expiresAt: '2026-02-01T00:00:00.000Z',
      };
      answer = sealedAnswer('sk-ant-oat-given', 3);
      expect(await build(runtime).check('claude')).toMatchObject({
        auth: 'ok',
        auth_problem: 'This login expires at 2026-02-01 00:00 UTC.',
      });
      runtime.loginReadiness = { ...runtime.loginReadiness, expiresAt: '2025-12-01T00:00:00.000Z' };
      expect(await build(runtime).check('claude')).toMatchObject({
        auth: 'expired',
        reason: 'provider_login_expired',
        auth_problem:
          'The claude login given to this machine has expired: it expired at 2025-12-01 00:00 UTC. Give it a new one.',
      });
    });
  });

  it('uses a given Vertex AI login once Claude signs in with it', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    answer = sealedAnswer(vertexCredentialFixture(), 4, 'vertex');
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect(await statuses.givenLogin('claude')).toEqual({
      status: 'connected',
      provider: 'claude',
      revision: '4',
      kind: 'vertex',
      credential: vertexCredentialFixture(),
    });
    expect(runtime.loginProbes.map((login) => login.kind)).toEqual(['vertex']);
  });

  describe('a given OpenCode Go key is checked with OpenCode Go', () => {
    it.each([
      [
        'rejected',
        "OpenCode Go didn't accept this key. Check it's copied in full and still active.",
      ],
      [
        'unsubscribed',
        'This key works, but its OpenCode account has no OpenCode Go subscription. Subscribe at opencode.ai, or use a key from an account that has one.',
      ],
    ] as const)('reports a %s key in its own fixed words', async (verdict, message) => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer('oc_sk_test-key-0001', 6, 'api-key', 'opencode');
      const statuses = buildBox(runtime, async () => verdict);
      const status = await statuses.check('opencode', { verify: true });
      expect(status).toMatchObject({
        auth: 'missing',
        auth_source: 'sealed',
        reason: 'provider_login_missing',
        auth_problem: message,
      });
      expect(statuses.loginProblem('opencode')).toEqual({ code: 'login_rejected', message });
      expect(JSON.stringify(status)).not.toContain('oc_sk_test-key-0001');
    });
  });

  describe('a given Vertex AI login is checked with Google', () => {
    function vertexBox(verdicts: LoginVerdict[]) {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      answer = sealedAnswer(vertexCredentialFixture(), 5, 'vertex');
      const asked: GivenLogin[] = [];
      const statuses = buildBox(runtime, async (login) => {
        asked.push(login);
        return verdicts.shift() ?? 'ok';
      });
      return { statuses, asked };
    }

    it('is ok only once Google gives a token', async () => {
      const { statuses, asked } = vertexBox(['ok']);
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'ok',
        auth_source: 'sealed',
      });
      expect(asked.map((login) => login.revision)).toEqual(['5']);
      expect(await statuses.givenLogin('claude')).toMatchObject({ kind: 'vertex' });
    });

    it('reports a key Google refuses as rejected, in fixed words only', async () => {
      const { statuses } = vertexBox(['rejected']);
      const status = await statuses.check('claude', { verify: true });
      expect(status).toMatchObject({
        auth: 'missing',
        auth_source: 'sealed',
        reason: 'provider_login_missing',
        auth_problem: "Google didn't accept this key.",
      });
      expect(statuses.loginProblem('claude')).toEqual({
        code: 'login_rejected',
        message: "Google didn't accept this key.",
      });
      expect(await statuses.givenLogin('claude')).toBeNull();
      // Nothing of the key in what is reported.
      const reported = JSON.stringify(status) + JSON.stringify(statuses.loginProblem('claude'));
      expect(reported).not.toContain('PRIVATE KEY');
      expect(reported).not.toContain('acme-ai');
    });

    it('reports a key Google took before and refuses now as expired', async () => {
      const { statuses } = vertexBox(['ok', 'rejected']);
      await statuses.check('claude', { verify: true });
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'expired',
        auth_source: 'sealed',
        reason: 'provider_login_expired',
        auth_problem: "Google didn't accept this key.",
      });
    });

    it('says "not checked", never ok, when Google cannot be reached, and tries again', async () => {
      const { statuses, asked } = vertexBox(['unreachable', 'ok']);
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'unknown',
        auth_source: 'sealed',
        auth_problem: "Couldn't reach Google to check this key. It will be checked again.",
      });
      expect(statuses.loginProblem('claude')?.code).toBe('login_not_checked');
      expect(statuses.hasUnchecked()).toBe(true);
      // Not kept: the next use asks Google again, and only then uses the login.
      expect(await statuses.givenLogin('claude')).toMatchObject({ kind: 'vertex' });
      expect(asked).toHaveLength(2);
    });

    it('keeps an answer for its revision until a forced check asks again', async () => {
      const { statuses, asked } = vertexBox(['ok', 'rejected']);
      await statuses.check('claude', { verify: true });
      expect((await statuses.check('claude')).auth).toBe('ok');
      expect(asked).toHaveLength(1);
      expect((await statuses.check('claude', { verify: true })).auth).toBe('expired');
      expect(asked).toHaveLength(2);
      // A rejected key stays rejected on an ordinary check, too.
      expect((await statuses.check('claude')).auth).toBe('expired');
      expect(asked).toHaveLength(2);
    });

    it('asks again for a new revision of the login', async () => {
      const { statuses, asked } = vertexBox(['rejected', 'ok']);
      await statuses.check('claude', { verify: true });
      answer = sealedAnswer(vertexCredentialFixture(), 6, 'vertex');
      expect((await statuses.check('claude')).auth).toBe('ok');
      expect(asked.map((login) => login.revision)).toEqual(['5', '6']);
    });

    it("with box mode off, never asks Google: the CLI's own check is the whole check", async () => {
      const runtime = new FakeRuntime();
      runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
      runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
      answer = sealedAnswer(vertexCredentialFixture(), 5, 'vertex');
      let asked = 0;
      const statuses = build(runtime, async () => {
        asked++;
        return 'rejected';
      });
      expect(await statuses.check('claude', { verify: true })).toMatchObject({
        auth: 'ok',
        auth_source: 'sealed',
      });
      expect(asked).toBe(0);
    });
  });

  it('refuses a Vertex AI login given for another provider than Claude', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    answer = sealedAnswer(vertexCredentialFixture(), 1, 'vertex', 'codex');
    const statuses = build(runtime);
    expect(await statuses.check('codex')).toMatchObject({ auth: 'missing' });
    expect(statuses.loginProblem('codex')).toEqual({
      code: 'internal',
      message: expect.stringContaining('Only Claude and Antigravity sign in through Vertex AI.'),
    });
    expect(runtime.loginProbes).toEqual([]);
  });

  it('keeps "signing in would not help" only beside the message it was said of', async () => {
    const pinned = {
      status: 'unauthenticated' as const,
      message: 'An administrator pins where Codex keeps logins.',
      models: [],
      loginHelps: false,
    };
    const signsIn = new FakeRuntime();
    signsIn.readiness = pinned;
    answer = sealedAnswer('sk-given', 1, 'setup-token', 'codex');
    const given = await build(signsIn).check('codex');
    expect(given).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect(given).not.toHaveProperty('login_helps');
    // The machine's own login is not the one agents use now.
    expect(given).not.toHaveProperty('auth_problem');

    const refused = new FakeRuntime();
    refused.readiness = pinned;
    refused.loginReadiness = { status: 'unauthenticated', message: 'Expired.', models: [] };
    expect(await build(refused).check('codex')).not.toHaveProperty('login_helps');

    // The machine's own login is still the one in use, and signing in still would not fix it.
    const unopened = new FakeRuntime();
    unopened.readiness = pinned;
    answer = sealedAnswer(vertexCredentialFixture(), 1, 'vertex', 'codex');
    const status = await build(unopened).check('codex');
    expect(status.auth_problem).toContain('Only Claude and Antigravity sign in through Vertex AI.');
    expect(status).toMatchObject({ auth: 'missing', login_helps: false });

    const none = new FakeRuntime();
    none.readiness = pinned;
    answer = null;
    reachable = false;
    expect(await build(none).check('codex')).toMatchObject({ login_helps: false });
  });

  it('says why a given login is not used', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'missing',
      reason: 'provider_login_missing',
    });
    expect(statuses.loginProblem('claude')?.code).toBe('provider_login_missing');

    answer = sealedAnswer('sk-ant-oat-expired');
    runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    runtime.loginReadiness = { status: 'unauthenticated', message: 'Token expired.', models: [] };
    const expired = await statuses.check('claude');
    expect(expired).toMatchObject({
      auth: 'expired',
      auth_source: 'sealed',
      reason: 'provider_login_expired',
    });
    expect(expired.auth_problem).toContain('Token expired.');
    expect(statuses.loginProblem('claude')?.message).toContain('Token expired.');
    expect(await statuses.givenLogin('claude')).toBeNull();

    answer = {
      ...sealedAnswer('sk-ant-oat-x'),
      sealed: { ...sealedAnswer('y').sealed, nonce: answer.sealed.nonce },
    };
    expect(await statuses.check('claude')).toMatchObject({ auth: 'missing' });
    expect(statuses.loginProblem('claude')?.code).toBe('internal');
  });

  it('doesn’t mark a given login expired when its sign-in check didn’t run, and checks again on the next use', async () => {
    // Just after a box wakes, the agents container's launcher isn't linked yet,
    // so the check can't run. That is no verdict on the login (1 Nov defect).
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    runtime.loginReadiness = {
      status: 'unknown',
      message: 'The sign-in check did not run (not_connected).',
      models: [],
    };
    answer = sealedAnswer(vertexCredentialFixture(), 2, 'vertex');
    const statuses = buildBox(runtime);
    const first = await statuses.check('claude');
    expect(first).toMatchObject({ auth: 'unknown', auth_source: 'sealed' });
    expect(first.reason).toBeUndefined();
    expect(first.auth_problem).toContain('did not run');
    expect(statuses.loginProblem('claude')).toBeNull();
    expect(statuses.hasUnchecked()).toBe(true);
    expect(await statuses.givenLogin('claude')).toBeNull();

    // The launcher links: the next use checks again at once, not ten minutes later.
    runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
    expect((await statuses.givenLogin('claude'))?.kind).toBe('vertex');
    expect(runtime.loginProbes).toHaveLength(3);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect(statuses.hasUnchecked()).toBe(false);
  });

  it('leaves a given login whose sign-in check didn’t run to its next use, not to every sweep', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    runtime.loginReadiness = { status: 'unknown', message: 'not linked', models: [] };
    answer = sealedAnswer(vertexCredentialFixture(), 2, 'vertex');
    const statuses = buildBox(runtime);
    await statuses.check('claude');
    expect(statuses.hasUnchecked()).toBe(true);
    // The first sweep checks every provider never checked; the next, run
    // seconds later by the status poll, finds nothing due.
    await statuses.refreshStale();
    const probes = runtime.loginProbes.length;
    await statuses.refreshStale();
    expect(runtime.loginProbes).toHaveLength(probes);
    // Its next use checks it again at once.
    await statuses.givenLogin('claude');
    expect(runtime.loginProbes).toHaveLength(probes + 1);
  });

  it('with box mode off, reads a sign-in check that did not run as before: expired', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    runtime.loginReadiness = {
      status: 'unknown',
      message: 'The sign-in check did not run (not_connected).',
      models: [],
    };
    answer = sealedAnswer(vertexCredentialFixture(), 2, 'vertex');
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'expired',
      auth_source: 'sealed',
      reason: 'provider_login_expired',
    });
    expect(statuses.loginProblem('claude')?.code).toBe('provider_login_expired');
    expect(statuses.hasUnchecked()).toBe(false);
  });

  it('keeps a given login that signed in while a later check can’t run', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    answer = sealedAnswer('sk-ant-oat-given', 5);
    const statuses = buildBox(runtime);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    runtime.loginReadiness = { status: 'unknown', message: 'not linked', models: [] };
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect((await statuses.givenLogin('claude'))?.credential).toBe('sk-ant-oat-given');
    // A new revision that can't be checked isn't used on trust.
    answer = sealedAnswer('sk-ant-oat-newer', 6);
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'unknown',
      auth_source: 'sealed',
    });
    expect(await statuses.givenLogin('claude')).toBeNull();
  });

  it('keeps a given login when Switch refuses the read with 403 hosted_v2_off, and never treats it as withdrawn', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    answer = sealedAnswer('sk-ant-oat-given', 8);
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    // Hosted agents switched off on the server while the box is still up.
    refusal = new ControllerApiError(
      403,
      'hosted_v2_off',
      'This server does not support cloud agents.',
      false,
      null
    );
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect((await statuses.givenLogin('claude'))?.credential).toBe('sk-ant-oat-given');
  });

  it('never keeps a withdrawn login because a sign-in check can’t run', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    answer = sealedAnswer('sk-ant-oat-given', 7);
    const statuses = build(runtime);
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    // Withdrawn in Switch while the box's check can't run: nothing is used.
    answer = null;
    runtime.loginReadiness = { status: 'unknown', message: 'not linked', models: [] };
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'missing',
      reason: 'provider_login_missing',
    });
    expect(await statuses.givenLogin('claude')).toBeNull();
    expect(statuses.hasUnchecked()).toBe(false);
  });

  it('still marks a given login that signed in expired when its sign-in check runs and fails', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    runtime.loginReadiness = { status: 'authenticated', message: 'Signed in.', models: [] };
    answer = sealedAnswer('sk-ant-oat-expired');
    const statuses = build(runtime);
    await statuses.check('claude');
    runtime.loginReadiness = { status: 'unauthenticated', message: 'Token expired.', models: [] };
    expect(await statuses.check('claude')).toMatchObject({
      auth: 'expired',
      reason: 'provider_login_expired',
    });
    expect(statuses.loginProblem('claude')?.code).toBe('provider_login_expired');
    // Cached as before: no further probe within the TTL.
    expect(await statuses.givenLogin('claude')).toBeNull();
    expect(runtime.loginProbes).toHaveLength(2);
  });

  it('says a given login that never signed in here was not accepted, and one it can’t confirm is kept as before', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    runtime.loginReadiness = { status: 'unauthenticated', message: 'Bad token.', models: [] };
    answer = sealedAnswer('sk-ant-oat-bad');
    const statuses = build(runtime);
    expect(await statuses.check('claude', { verify: true })).toMatchObject({
      auth: 'missing',
      auth_source: 'sealed',
      reason: 'provider_login_missing',
      auth_problem: 'The claude login given to this machine was not accepted: Bad token.',
    });
    expect(statuses.loginProblem('claude')?.code).toBe('login_rejected');
    // A test that could not tell is not a refusal.
    answer = sealedAnswer('sk-ant-oat-unsure', 2);
    runtime.loginReadiness = { status: 'unconfirmed', message: 'Could not tell.', models: [] };
    await statuses.check('claude', { verify: true });
    expect(statuses.loginProblem('claude')?.code).toBe('provider_login_expired');
  });

  it('keeps the login it holds while Switch cannot be asked', async () => {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: '', models: [] };
    answer = sealedAnswer('sk-ant-oat-given');
    const statuses = build(runtime);
    await statuses.check('claude');
    reachable = false;
    expect(await statuses.check('claude')).toMatchObject({ auth: 'ok', auth_source: 'sealed' });
    expect((await statuses.givenLogin('claude'))?.credential).toBe('sk-ant-oat-given');
    statuses.disableGiven();
    expect(await statuses.givenLogin('claude')).toBeNull();
  });
});

/** `path` as a pattern: Windows names a CLI with PATHEXT's casing, `.CMD`. */
function escape(path: string): string {
  return path.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

describe('PathProviderLocator', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-path-'));
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it('finds a CLI by the plugin’s binary names, and reads its version', async () => {
    const script = await writeNodeCli(dir, 'cursor-agent', 'console.log("2026.01.15-abc")');
    writeFileSync(join(dir, 'claude'), 'not executable');
    const locator = new PathProviderLocator(
      () => ['/nonexistent', dir].join(delimiter),
      join(dir, 'probe-home')
    );
    expect(await locator.locate('cursor')).toEqual({
      path: expect.stringMatching(new RegExp(`^${escape(script)}$`, 'i')),
      version: '2026.01.15-abc',
      versionProblem: null,
    });
    expect(await locator.locate('claude')).toBeNull();
    expect(await locator.locate('codex')).toBeNull();
  });

  it('finds Google’s agy for Antigravity ahead of a legacy antigravity-acp, on every OS', async () => {
    expect(providerUnsupportedReason('antigravity', 'win32')).toBeNull();
    const legacy = await writeNodeCli(dir, 'antigravity-acp', 'console.log("1.1.1")');
    const locator = new PathProviderLocator(() => dir, join(dir, 'probe-home'));
    expect(await locator.locate('antigravity')).toEqual({
      path: expect.stringMatching(new RegExp(`^${escape(legacy)}$`, 'i')),
      version: '1.1.1',
      versionProblem: null,
    });
    const agy = await writeNodeCli(dir, 'agy', 'console.log("1.5.1")');
    expect(await locator.locate('antigravity')).toEqual({
      path: expect.stringMatching(new RegExp(`^${escape(agy)}$`, 'i')),
      version: '1.5.1',
      versionProblem: null,
    });
  });

  it('reads the version of a CLI that writes in its home first, with a home of its own', async () => {
    const script = await writeNodeCli(
      dir,
      'opencode',
      `const { mkdirSync } = require('node:fs');
       const { join } = require('node:path');
       mkdirSync(join(process.env.XDG_DATA_HOME, 'opencode'), { recursive: true });
       mkdirSync(join(process.env.HOME, '.cache'), { recursive: true });
       console.log('1.18.35');`
    );
    const previous = process.env.HOME;
    process.env.HOME = '/nonexistent';
    try {
      const located = await new PathProviderLocator(() => dir, join(dir, 'probe-home')).locate(
        'opencode'
      );
      expect(located).toEqual({
        path: expect.stringMatching(new RegExp(`^${escape(script)}$`, 'i')),
        version: '1.18.35',
        versionProblem: null,
      });
    } finally {
      process.env.HOME = previous;
    }
  });
});

describe('the version of a CLI that updates itself', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-self-update-'));
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it('is read with its updating off, so it is the version installed', async () => {
    // Copilot runs a build it downloaded for itself unless COPILOT_AUTO_UPDATE is false.
    await writeNodeCli(
      dir,
      'copilot',
      `console.log(process.env.COPILOT_AUTO_UPDATE === 'false' ? '1.0.123' : '1.0.124')`
    );
    const located = await new PathProviderLocator(() => dir, join(dir, 'probe-home')).locate(
      'copilot'
    );
    expect(located?.version).toBe('1.0.123');
  });
});

describe('the version of a CLI whose launcher keeps its builds under the home it was installed in', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-launcher-'));
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  // Junie's curl install: a shim that runs the build under JUNIE_DATA, else
  // under $HOME, and fails without one.
  const junieShim = () =>
    writeNodeCli(
      dir,
      'junie',
      `const { existsSync } = require('node:fs');
       const { join } = require('node:path');
       const data = process.env.JUNIE_DATA || join(process.env.HOME, '.local', 'share', 'junie');
       if (!existsSync(join(data, 'current'))) {
         console.error('[Junie] Run: curl -fsSL https://junie.jetbrains.com/install.sh | bash');
         process.exit(1);
       }
       console.log('Junie version: 26.12.1 (4289.3)');`
    );

  it('is read from the builds under the real home, though the probe has a home of its own', async () => {
    await junieShim();
    const home = join(dir, 'home');
    mkdirSync(join(home, '.local', 'share', 'junie', 'current'), { recursive: true });
    const previous = { HOME: process.env.HOME, JUNIE_DATA: process.env.JUNIE_DATA };
    process.env.HOME = home;
    delete process.env.JUNIE_DATA;
    try {
      const located = await new PathProviderLocator(() => dir, join(dir, 'probe-home')).locate(
        'junie'
      );
      expect(located).toMatchObject({ version: '26.12.1', versionProblem: null });
    } finally {
      process.env.HOME = previous.HOME;
      if (previous.JUNIE_DATA === undefined) delete process.env.JUNIE_DATA;
      else process.env.JUNIE_DATA = previous.JUNIE_DATA;
    }
  });

  it('is read for Hermes with HERMES_HOME under the real home, where it finds its environment', async () => {
    // Hermes refuses to start unless its environment is under HERMES_HOME, else ~/.hermes.
    await writeNodeCli(
      dir,
      'hermes',
      `const { existsSync } = require('node:fs');
       const { join } = require('node:path');
       const home = process.env.HERMES_HOME || join(process.env.HOME, '.hermes');
       if (!existsSync(join(home, 'hermes-agent'))) {
         console.error('Hermes is not installed in ' + home);
         process.exit(1);
       }
       console.log('Hermes Agent v1.0.0 (' + home + ')');`
    );
    const home = join(dir, 'home');
    mkdirSync(join(home, '.hermes', 'hermes-agent'), { recursive: true });
    const previous = { HOME: process.env.HOME, HERMES_HOME: process.env.HERMES_HOME };
    process.env.HOME = home;
    delete process.env.HERMES_HOME;
    try {
      const located = await new PathProviderLocator(() => dir, join(dir, 'probe-home')).locate(
        'hermes'
      );
      expect(located).toMatchObject({ version: '1.0.0', versionProblem: null });
    } finally {
      process.env.HOME = previous.HOME;
      if (previous.HERMES_HOME === undefined) delete process.env.HERMES_HOME;
      else process.env.HERMES_HOME = previous.HERMES_HOME;
    }
  });

  it('keeps a JUNIE_DATA the controller was started with', async () => {
    await junieShim();
    const data = join(dir, 'elsewhere');
    mkdirSync(join(data, 'current'), { recursive: true });
    const previous = process.env.JUNIE_DATA;
    process.env.JUNIE_DATA = data;
    try {
      const located = await new PathProviderLocator(() => dir, join(dir, 'probe-home')).locate(
        'junie'
      );
      expect(located?.version).toBe('26.12.1');
    } finally {
      if (previous === undefined) delete process.env.JUNIE_DATA;
      else process.env.JUNIE_DATA = previous;
    }
  });
});

describe('a CLI whose version cannot be read', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-version-'));
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  it('says why, so the report can carry it', async () => {
    const script = await writeNodeCli(
      dir,
      'opencode',
      'console.error("EROFS: read-only file system"); process.exit(1);'
    );
    const located = await new PathProviderLocator(() => dir, join(dir, 'probe-home')).locate(
      'opencode'
    );
    expect(located).toEqual({
      path: expect.stringMatching(new RegExp(`^${escape(script)}$`, 'i')),
      version: null,
      versionProblem: 'exited 1: EROFS: read-only file system',
    });
    expect(
      providerStatusFrom('opencode', located, null, '2026-01-01T00:00:00Z').version_problem
    ).toBe('exited 1: EROFS: read-only file system');
  });
});

describe('toolStatuses', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-tools-'));
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  // PATH is looked up as this machine does, so the POSIX case runs off Windows.
  it.skipIf(process.platform === 'win32')('reports git and gh as found on PATH', async () => {
    writeFileSync(join(dir, 'git'), '#!/bin/sh\n');
    chmodSync(join(dir, 'git'), 0o755);
    writeFileSync(join(dir, 'gh'), 'not executable');
    expect(await toolStatuses(`/nonexistent:${dir}`, 'linux', join(dir, 'tools'))).toEqual([
      { tool: 'git', state: 'ok' },
      { tool: 'gh', state: 'missing' },
    ]);
  });

  it('reports git and gh as unsupported on Windows', async () => {
    const noVendorTools = join(dir, 'tools');
    expect(await toolStatuses(dir, 'win32', noVendorTools)).toEqual([
      { tool: 'git', state: 'unsupported' },
      { tool: 'gh', state: 'unsupported' },
    ]);
  });

  it('reports each vendor tool a session here has set up', async () => {
    const tools = join(dir, 'tools');
    mkdirSync(tools);
    const entry = (state: string) => ({
      version: '1.2.3',
      target: 'linux-x64',
      state,
      detail: null,
      checked_at: '2026-10-08T00:00:00Z',
    });
    writeFileSync(
      join(tools, 'status.json'),
      JSON.stringify({ zcli: entry('failed'), excli: entry('ok'), wincli: entry('unsupported') })
    );
    expect(await toolStatuses('/nonexistent', 'linux', tools)).toEqual([
      { tool: 'git', state: 'missing' },
      { tool: 'gh', state: 'missing' },
      { tool: 'excli', state: 'ok' },
      { tool: 'wincli', state: 'unsupported' },
      { tool: 'zcli', state: 'missing' },
    ]);
  });
});

describe('StatusCollector', () => {
  let dir: string;
  let store: ControllerStore;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-status-'));
    store = ControllerStore.open(join(dir, 'controller.db'));
  });
  afterEach(() => {
    store.close();
    rmSync(dir, { recursive: true, force: true });
  });

  it("reports the agents' disk on a split box, and 0 of 0 (no figure) when it's unknown, never the data folder's", async () => {
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    const collectorWith = (disk?: () => Promise<{ free: number; total: number } | null>) =>
      new StatusCollector({
        context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
        box: true,
        store,
        runtime,
        providers,
        tools: async () => [],
        attached: () => true,
        dataDir: dir,
        ...(disk ? { disk } : {}),
        workspacesDir: join(dir, 'workspaces'),
        deviceId: null,
        version: '0.1.0',
        updatedBy: 'self',
        supervised: false,
        deliversSecrets: false,
        now: () => NOW,
        meminfo: async () => null,
      });
    const assignment = { revision: 1, agents: [] };
    const agents = await collectorWith(async () => ({
      free: 12_000_000_000,
      total: 15_000_000_000,
    })).collect(assignment);
    expect(agents.machine).toMatchObject({
      disk_free_bytes: 12_000_000_000,
      disk_total_bytes: 15_000_000_000,
    });
    // Marked as the agents' volume, so Switch shows it.
    expect(agents.machine.disk_scope).toBe('workspace');
    expect(statusReportSchema.safeParse({ ...agents, seq: 1 }).success).toBe(true);

    for (const unknown of [async () => null, async () => Promise.reject(new Error('lost'))]) {
      const report = await collectorWith(unknown).collect(assignment);
      expect(report.machine).toMatchObject({ disk_free_bytes: 0, disk_total_bytes: 0 });
      expect(report.machine.disk_scope).toBe('unknown');
      expect(statusReportSchema.safeParse({ ...report, seq: 1 }).success).toBe(true);
    }

    // No reader (not a split box): the data folder's own file system, as before.
    const own = await collectorWith().collect(assignment);
    expect(own.machine.disk_total_bytes).toBeGreaterThan(0);
    // The data folder may be the controller's own volume: never marked as the agents'.
    expect(own.machine.disk_scope).toBe('unknown');
  });

  it("reports the box's /proc/meminfo figures when there are some, and leaves them out when not", async () => {
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    const collectorWith = (meminfo: () => Promise<{ anon: number; cached: number } | null>) =>
      new StatusCollector({
        context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
        box: true,
        store,
        runtime,
        providers,
        tools: async () => [],
        attached: () => true,
        dataDir: dir,
        workspacesDir: join(dir, 'workspaces'),
        deviceId: null,
        version: '0.1.0',
        updatedBy: 'self',
        supervised: false,
        deliversSecrets: false,
        now: () => NOW,
        meminfo,
      });
    const assignment = { revision: 1, agents: [] };
    const read = await collectorWith(async () => ({
      anon: 940_496 * 1024,
      cached: 571_544 * 1024,
    })).collect(assignment);
    expect(read.machine).toMatchObject({
      mem_anon_bytes: 963_067_904,
      mem_cached_bytes: 585_261_056,
    });
    expect(statusReportSchema.safeParse({ ...read, seq: 1 }).success).toBe(true);

    const none = await collectorWith(async () => null).collect(assignment);
    expect(none.machine).not.toHaveProperty('mem_anon_bytes');
    expect(none.machine).not.toHaveProperty('mem_cached_bytes');
    expect(statusReportSchema.safeParse({ ...none, seq: 1 }).success).toBe(true);
    // A new reading alone does not count as a change worth reporting early.
    expect(statusFingerprint(read)).toBe(statusFingerprint(none));
  });

  it("reports the box's CPU share when there is one, and leaves it out when not", async () => {
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    const collectorWith = (cpuPercent: () => Promise<number | null>) =>
      new StatusCollector({
        context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
        box: true,
        store,
        runtime,
        providers,
        tools: async () => [],
        attached: () => true,
        dataDir: dir,
        workspacesDir: join(dir, 'workspaces'),
        deviceId: null,
        version: '0.1.0',
        updatedBy: 'self',
        supervised: false,
        deliversSecrets: false,
        now: () => NOW,
        cpuPercent,
      });
    const assignment = { revision: 1, agents: [] };
    const read = await collectorWith(async () => 37.5).collect(assignment);
    expect(read.machine.cpu_used_percent).toBe(37.5);
    expect(statusReportSchema.safeParse({ ...read, seq: 1 }).success).toBe(true);
    const none = await collectorWith(async () => null).collect(assignment);
    expect(none.machine).not.toHaveProperty('cpu_used_percent');
    // A new reading alone does not count as a change worth reporting early.
    expect(statusFingerprint(read)).toBe(statusFingerprint(none));
    const tooHigh = { ...read, seq: 1, machine: { ...read.machine, cpu_used_percent: 100.5 } };
    expect(statusReportSchema.safeParse(tooHigh).success).toBe(false);
  });

  it('lists restarting among what it can do only when something starts it again', async () => {
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    const features = async (supervised: boolean) => {
      const report = await new StatusCollector({
        context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
        box: false,
        store,
        runtime,
        providers,
        tools: async () => [],
        attached: () => true,
        dataDir: dir,
        workspacesDir: join(dir, 'workspaces'),
        deviceId: null,
        version: '0.1.0',
        updatedBy: 'self',
        supervised,
        deliversSecrets: false,
        now: () => NOW,
      }).collect({ revision: 1, agents: [] });
      expect(statusReportSchema.safeParse({ ...report, seq: 1 }).success).toBe(true);
      return report.controller.features;
    };
    // Run by Switch Console or as a service.
    expect(await features(true)).toEqual([
      'provider.login.browser',
      'skills.isolated',
      'skills.pieces',
      'skills.rooms',
      'provider.login.kiro_choice',
      'controller.restart',
    ]);
    // Run by hand: it refuses a restart, so says it can't.
    expect(await features(false)).toEqual([
      'provider.login.browser',
      'skills.isolated',
      'skills.pieces',
      'skills.rooms',
      'provider.login.kiro_choice',
      'controller.unsupervised',
    ]);
  });

  it('builds a report the protocol accepts, keeping since across reports', async () => {
    let clock = NOW;
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => clock,
      log: silentLogger,
      onChange: () => {},
    });
    await providers.check('claude');
    const collector = new StatusCollector({
      box: false,
      store,
      runtime,
      providers,
      tools: async () => [
        { tool: 'git', state: 'ok' },
        { tool: 'gh', state: 'missing' },
      ],
      attached: () => true,
      dataDir: dir,
      workspacesDir: join(dir, 'workspaces'),
      context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
      deviceId: 'd'.repeat(64),
      version: '0.1.0',
      updatedBy: 'self',
      supervised: false,
      deliversSecrets: false,
      now: () => clock,
    });
    store.recordApplied('agent-1', 2, '2026-01-01T11:00:00Z');
    store.recordRestart('agent-1', NOW - 60_000);
    runtime.agents.set('agent-1', observed({ alive: true, health: health('connecting') }));
    const assignment = { revision: 7, agents: [entry()] };
    const first = await collector.collect(assignment);
    expect(statusReportSchema.safeParse({ ...first, seq: 1 }).success).toBe(true);
    expect(first.controller).toEqual({
      version: '0.1.0',
      protocol: 2,
      assignment_revision: 7,
      updated_by: 'self',
      started_at: '2026-01-01T12:00:00.000Z',
      features: [
        'provider.login.browser',
        'skills.isolated',
        'skills.pieces',
        'skills.rooms',
        'provider.login.kiro_choice',
        'controller.unsupervised',
      ],
    });
    expect(first.providers.map((p) => p.provider)).toEqual(['claude']);
    expect(first.tools).toEqual([
      { tool: 'git', state: 'ok' },
      { tool: 'gh', state: 'missing' },
    ]);
    expect(first.agents[0]).toMatchObject({
      agent_id: 'agent-1',
      applied_revision: 2,
      process: 'starting',
      since: '2026-01-01T11:30:00Z',
      sessions: { active: 2, ids: ['session-a', 'session-b'] },
      restarts_10m: 1,
    });
    expect(first.agents[0]!.directory).toBeNull();
    expect(first.machine.sessions_running).toBe(2);
    expect(first.machine.workspaces_dir).toBe(join(dir, 'workspaces'));
    expect(first.machine.device_id).toBe('d'.repeat(64));
    expect(first.machine.disk_total_bytes).toBeGreaterThan(0);

    clock += 1000;
    runtime.agents.set(
      'agent-1',
      observed({ alive: true, health: { ...health('connecting')!, since: 'later' } })
    );
    const second = await collector.collect(assignment);
    // The process start, not the report's time: it only changes on a restart.
    expect(second.controller.started_at).toBe('2026-01-01T12:00:00.000Z');
    expect(second.agents[0]!.since).toBe('2026-01-01T11:30:00Z');
    expect(statusFingerprint(second)).toBe(statusFingerprint(first));

    runtime.agents.set(
      'agent-1',
      observed({
        alive: true,
        health: health('connecting'),
        configured: {
          provider: 'claude',
          cwd: '/work/scout',
          runtimeMode: 'approval-required',
          permissionMode: null,
          localMcpSignature: '',
        },
      })
    );
    const resolved = await collector.collect(assignment);
    expect(resolved.agents[0]!.directory).toBe('/work/scout');
    expect(statusFingerprint(resolved)).not.toBe(statusFingerprint(second));

    runtime.agents.set('agent-1', observed({ failure: 'boom' }));
    const third = await collector.collect(assignment);
    expect(third.agents[0]).toMatchObject({
      process: 'failed',
      since: new Date(clock).toISOString(),
    });
    expect(statusFingerprint(third)).not.toBe(statusFingerprint(resolved));
  });

  it('reports skills that didn’t reach an agent, and what is largest in a config too large to write', async () => {
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    const collector = new StatusCollector({
      box: false,
      store,
      runtime,
      providers,
      tools: async () => [],
      attached: () => true,
      skillsProblems: () => [
        { code: 'fetch_failed', names: ['runbook'], previous: true },
        { code: 'fetch_failed', names: ['checklist'] },
      ],
      configTooLarge: () => 'rooms',
      dataDir: dir,
      workspacesDir: join(dir, 'workspaces'),
      context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
      deviceId: 'd'.repeat(64),
      version: '0.1.0',
      updatedBy: 'self',
      supervised: false,
      deliversSecrets: false,
      now: () => NOW,
    });
    const assignment = { revision: 7, agents: [entry()] };
    store.recordFailure(
      'agent-1',
      { revision: entry().revision, reason: 'config_too_large', detail: 'Too large.' },
      '2026-01-01T11:00:00Z'
    );
    // Its skill index beside its config doesn't read: it runs without its skills.
    runtime.agents.set('agent-1', observed({ skillIndex: 'damaged' }));
    const report = await collector.collect(assignment);
    expect(statusReportSchema.safeParse({ ...report, seq: 1 }).success).toBe(true);
    expect(report.agents[0]).toMatchObject({
      reason: 'config_too_large',
      config_too_large_part: 'rooms',
      skills_problem: [
        { code: 'fetch_failed', names: ['runbook'], previous: true },
        { code: 'fetch_failed', names: ['checklist'] },
        { code: 'unreadable', names: [] },
      ],
    });
  });

  it('says an agent with skills runs without them when its index is missing, from disk alone', async () => {
    const runtime = new FakeRuntime();
    runtime.skillStore = () => localPieceStore(join(dir, 'pieces'));
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    // A controller that has just started: it knows nothing it wrote.
    const collector = new StatusCollector({
      box: false,
      store,
      runtime,
      providers,
      tools: async () => [],
      attached: () => true,
      dataDir: dir,
      workspacesDir: join(dir, 'workspaces'),
      context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
      deviceId: 'd'.repeat(64),
      version: '0.1.0',
      updatedBy: 'self',
      supervised: false,
      deliversSecrets: false,
      now: () => NOW,
    });
    const withSkills = entry({
      definition: {
        ...entry().definition,
        skill_index: { skills: [{ name: 'runbook', digest: 'a'.repeat(64), bytes: 9 }], own: [0] },
      },
    });
    store.recordApplied('agent-1', withSkills.revision, '2026-01-01T11:00:00Z');
    runtime.agents.set(
      'agent-1',
      observed({ alive: true, health: health('connected'), skillIndex: 'missing' })
    );
    const problems = async (assigned: AgentAssignment) =>
      (await collector.collect({ revision: 7, agents: [assigned] })).agents[0]!.skills_problem;
    expect(await problems(withSkills)).toEqual([{ code: 'unreadable', names: [] }]);
    // With no skills assigned, no index is what it should have.
    expect(await problems(entry())).toBeUndefined();
  });

  it('in box mode, builds a report the protocol accepts, with what only a box reports', async () => {
    let clock = NOW;
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => clock,
      log: silentLogger,
      onChange: () => {},
    });
    await providers.check('claude');
    const awakeSeen: [string, number][] = [];
    const agentsSeen: string[][] = [];
    const collector = new StatusCollector({
      context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
      box: true,
      store,
      runtime,
      providers,
      tools: async () => [
        { tool: 'git', state: 'ok' },
        { tool: 'gh', state: 'missing' },
      ],
      attached: () => true,
      // The box valve: its cap is reported, and it hears each agent's awake count.
      onAgentAwake: (agentId, awake) => void awakeSeen.push([agentId, awake]),
      onAgentsSeen: (ids) => void agentsSeen.push([...ids]),
      sessionsMax: () => 12,
      valveHosts: () => ({ joined: 2, hosts: 3 }),
      valveMemory: () => 'unprotected',
      gatewayCounts: () => ({ agents: 4, refused: 1 }),
      // The valve's count is left out while the valve is off.
      boxCounts: () => ({ valveParks: null }),
      dataDir: dir,
      workspacesDir: join(dir, 'workspaces'),
      deviceId: 'd'.repeat(64),
      version: '0.1.0',
      updatedBy: 'self',
      supervised: false,
      deliversSecrets: false,
      now: () => clock,
    });
    store.recordApplied('agent-1', 2, '2026-01-01T11:00:00Z');
    store.recordRestart('agent-1', NOW - 60_000);
    runtime.agents.set('agent-1', observed({ alive: true, health: health('connecting') }));
    const assignment = { revision: 7, agents: [entry()] };
    const first = await collector.collect(assignment);
    expect(statusReportSchema.safeParse({ ...first, seq: 1 }).success).toBe(true);
    expect(first.controller).toEqual({
      version: '0.1.0',
      protocol: 2,
      assignment_revision: 7,
      updated_by: 'self',
      started_at: '2026-01-01T12:00:00.000Z',
      features: [
        'provider.login.browser',
        'skills.isolated',
        'skills.pieces',
        'skills.rooms',
        'provider.login.kiro_choice',
        'provider.model_logins',
        'provider.antigravity_vertex',
        'controller.unsupervised',
      ],
    });
    expect(first.providers.map((p) => p.provider)).toEqual(['claude']);
    expect(first.tools).toEqual([
      { tool: 'git', state: 'ok' },
      { tool: 'gh', state: 'missing' },
    ]);
    expect(first.agents[0]).toMatchObject({
      agent_id: 'agent-1',
      applied_revision: 2,
      process: 'starting',
      since: '2026-01-01T11:30:00Z',
      sessions: { active: 2, ids: ['session-a', 'session-b'] },
      restarts_10m: 1,
    });
    expect(first.agents[0]!.directory).toBeNull();
    expect(first.machine.sessions_running).toBe(2);
    expect(first.machine.sessions_max).toBe(12);
    expect(first.machine).toMatchObject({ valve_hosts: 3, valve_hosts_joined: 2 });
    // A box whose memory the valve has never read is reported, so an operator sees it.
    expect(first.machine.valve_memory).toBe('unprotected');
    expect(first.machine).toMatchObject({
      gateway_agents: 4,
      gateway_refused: 1,
    });
    // The gateway has no daily call cap.
    expect(first.machine).not.toHaveProperty('gateway_calls_today');
    expect(first.machine).not.toHaveProperty('gateway_capped');
    expect(first.machine).not.toHaveProperty('gateway_daily_cap');
    expect(first.machine).not.toHaveProperty('valve_parks');
    expect(awakeSeen).toEqual([['agent-1', 2]]);
    expect(agentsSeen).toEqual([['agent-1']]);
    expect(first.machine.workspaces_dir).toBe(join(dir, 'workspaces'));
    expect(first.machine.device_id).toBe('d'.repeat(64));
    expect(first.machine.disk_total_bytes).toBeGreaterThan(0);

    clock += 1000;
    runtime.agents.set(
      'agent-1',
      observed({ alive: true, health: { ...health('connecting')!, since: 'later' } })
    );
    const second = await collector.collect(assignment);
    // The process start, not the report's time: it only changes on a restart.
    expect(second.controller.started_at).toBe('2026-01-01T12:00:00.000Z');
    expect(second.agents[0]!.since).toBe('2026-01-01T11:30:00Z');
    expect(statusFingerprint(second)).toBe(statusFingerprint(first));

    runtime.agents.set(
      'agent-1',
      observed({
        alive: true,
        health: health('connecting'),
        configured: {
          provider: 'claude',
          cwd: '/work/scout',
          runtimeMode: null,
          permissionMode: null,
          localMcpSignature: '',
        },
      })
    );
    const resolved = await collector.collect(assignment);
    expect(resolved.agents[0]!.directory).toBe('/work/scout');
    expect(statusFingerprint(resolved)).not.toBe(statusFingerprint(second));

    runtime.agents.set(
      'agent-1',
      observed({
        alive: true,
        health: {
          ...health('connected')!,
          sessions: { 'session-a': 'parked', 'session-b': 'parked' },
        },
      })
    );
    const parked = await collector.collect(assignment);
    expect(parked.agents[0]!.sessions).toEqual({ active: 2, ids: ['session-a', 'session-b'] });
    expect(parked.machine.sessions_running).toBe(0);

    // Messages waiting for room: reported with the oldest, and only while any wait.
    runtime.agents.set(
      'agent-1',
      observed({
        alive: true,
        health: {
          ...health('connected')!,
          waitingForRoom: { count: 2, oldestSince: '2026-01-01T11:59:00.000Z' },
        },
      })
    );
    const waiting = await collector.collect(assignment);
    expect(waiting.agents[0]!.waiting_for_room).toEqual({
      count: 2,
      oldest_since: '2026-01-01T11:59:00.000Z',
    });
    expect(statusReportSchema.safeParse({ ...waiting, seq: 2 }).success).toBe(true);
    runtime.agents.set(
      'agent-1',
      observed({
        alive: true,
        health: { ...health('connected')!, waitingForRoom: { count: 0, oldestSince: null } },
      })
    );
    expect((await collector.collect(assignment)).agents[0]).not.toHaveProperty('waiting_for_room');

    runtime.agents.set('agent-1', observed({ failure: 'boom' }));
    const third = await collector.collect(assignment);
    expect(third.agents[0]).toMatchObject({
      process: 'failed',
      since: new Date(clock).toISOString(),
    });
    expect(statusFingerprint(third)).not.toBe(statusFingerprint(resolved));
  });

  it('with box mode off, reports exactly as before, whatever box parts it is given', async () => {
    const runtime = new FakeRuntime();
    const providers = new ProviderStatuses({
      providers: REGISTERED_PROVIDERS,
      box: false,
      locator: new FakeLocator(),
      runtime,
      sealed: null,
      probeCwd: dir,
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    const called: string[] = [];
    const collector = new StatusCollector({
      context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
      box: false,
      store,
      runtime,
      providers,
      tools: async () => [],
      attached: () => true,
      rest: () => {
        called.push('rest');
        return { kind: 'resting', sessions: ['session-z'] };
      },
      streamCarries: () => true,
      disk: async () => {
        called.push('disk');
        return { free: 1, total: 2 };
      },
      onAgentAwake: () => void called.push('onAgentAwake'),
      onAgentsSeen: () => void called.push('onAgentsSeen'),
      sessionsMax: () => 12,
      valveHosts: () => ({ joined: 2, hosts: 3 }),
      valveMemory: () => 'unprotected',
      gatewayCounts: () => ({ agents: 4, refused: 1 }),
      boxCounts: () => ({ valveParks: 1 }),
      operatorExec: true,
      meminfo: async () => {
        called.push('meminfo');
        return { anon: 1, cached: 2 };
      },
      cpuPercent: async () => {
        called.push('cpuPercent');
        return 50;
      },
      dataDir: dir,
      workspacesDir: join(dir, 'workspaces'),
      deviceId: null,
      version: '0.1.0',
      updatedBy: 'self',
      supervised: false,
      deliversSecrets: false,
      now: () => NOW,
    });
    store.recordApplied('agent-1', 2, '2026-01-01T11:00:00Z');
    runtime.agents.set(
      'agent-1',
      observed({
        alive: true,
        health: {
          ...health('connected')!,
          sessions: { 'session-a': 'parked', 'session-b': 'parked' },
          waitingForRoom: { count: 2, oldestSince: '2026-01-01T11:59:00.000Z' },
        },
      })
    );
    const report = await collector.collect({ revision: 7, agents: [entry()] });
    expect(statusReportSchema.safeParse({ ...report, seq: 1 }).success).toBe(true);
    const agent = report.agents[0]!;
    // The host's own sessions, not a rest's; no state and no waiting.
    expect(agent.sessions).toEqual({ active: 2, ids: ['session-a', 'session-b'] });
    expect(agent).not.toHaveProperty('session');
    expect(agent).not.toHaveProperty('waiting_for_room');
    expect(agent.oom_kills).toBe(0);
    // Every placement counts, as before: parking is a box's.
    expect(report.machine.sessions_running).toBe(2);
    expect(report.machine.sessions_max).toBe(0);
    expect(Object.keys(report.machine).sort()).toEqual(
      [
        'disk_free_bytes',
        'disk_total_bytes',
        'mem_free_bytes',
        'mem_total_bytes',
        'platform',
        'sessions_max',
        'sessions_running',
        'workspaces_dir',
      ].sort()
    );
    // The data folder's own disk, not the agents' measure.
    expect(report.machine.disk_total_bytes).toBeGreaterThan(2);
    expect(called).toEqual([]);
  });
});

describe('statusFingerprint', () => {
  it('changes when only a provider’s auth problem changes', () => {
    const report = (authProblem?: string) =>
      ({
        controller: { assignment_revision: 1 },
        providers: [
          {
            provider: 'claude',
            installed: true,
            version: '2.1.0',
            auth: 'missing',
            ...(authProblem ? { auth_problem: authProblem } : {}),
          },
        ],
        tools: [],
        agents: [],
      }) as unknown as Parameters<typeof statusFingerprint>[0];
    expect(statusFingerprint(report('Invalid API key'))).not.toBe(
      statusFingerprint(report('Not logged in'))
    );
    expect(statusFingerprint(report())).not.toBe(statusFingerprint(report('Invalid API key')));
  });
});

describe('reportFingerprint', () => {
  const report = (session: 'parked' | 'waking' | 'active' | null) =>
    ({
      controller: { assignment_revision: 1 },
      providers: [],
      tools: [],
      agents: [
        {
          agent_id: 'user-a-lead',
          applied_revision: 1,
          process: 'running',
          attached: true,
          sessions: { active: 1, ids: ['session-lead'] },
          session,
        },
      ],
    }) as unknown as Parameters<typeof reportFingerprint>[0];

  it('changes when only where the sessions stand changes, which statusFingerprint does not see', () => {
    // 26 Oct: parked, then waking, then active, with nothing else changing.
    const [parked, waking, active] = (['parked', 'waking', 'active'] as const).map(report);
    expect(new Set([parked, waking, active].map(reportFingerprint)).size).toBe(3);
    expect(new Set([parked, waking, active].map(statusFingerprint)).size).toBe(1);
    expect(reportFingerprint(report(null))).not.toBe(reportFingerprint(parked));
  });

  it('changes when messages start or stop waiting for room, so the card shows within a poll', () => {
    const idle = report('parked');
    const waiting = structuredClone(idle);
    (waiting.agents[0] as { waiting_for_room?: unknown }).waiting_for_room = {
      count: 1,
      oldest_since: '2026-10-27T12:00:00Z',
    };
    expect(reportFingerprint(waiting)).not.toBe(reportFingerprint(idle));
    expect(statusFingerprint(waiting)).toBe(statusFingerprint(idle));
  });
});

describe('sessionChangeEntries (tail log)', () => {
  // A rerun on a test box: reply at +3.16 s, 'waking' reached Switch at +3.5 s,
  // 'active' at +9.0 s. The log must show each move with its times.
  const t0 = Date.parse('2026-10-27T08:30:00.000Z');
  const report = (seq: number, session: 'parked' | 'waking' | 'active' | null) =>
    ({
      seq,
      agents: [
        { agent_id: 'user-a-lead', session },
        { agent_id: 'user-a-qa', session: 'parked' },
      ],
    }) as unknown as Parameters<typeof sessionChangeEntries>[1];

  it('logs one entry per agent whose sessions moved, with ids, states and times only', () => {
    const before = sessionsSent(report(1, 'parked'));
    const entries = sessionChangeEntries(before, report(2, 'waking'), {
      checkedAt: t0 + 3_400,
      sentAt: t0 + 3_500,
      skippedAt: null,
    });
    expect(entries).toEqual([
      {
        message: 'Status report carried a session change',
        fields: {
          agent_id: 'user-a-lead',
          seq: 2,
          from: 'parked',
          to: 'waking',
          checked_at: '2026-10-27T08:30:03.400Z',
          sent_at: '2026-10-27T08:30:03.500Z',
          reason: 'seen at this check',
        },
      },
    ]);
  });

  it('names the skipped check when a change waited behind a report on its way', () => {
    const before = sessionsSent(report(2, 'waking'));
    const [entry] = sessionChangeEntries(before, report(3, 'active'), {
      checkedAt: t0 + 8_900,
      sentAt: t0 + 9_000,
      skippedAt: t0 + 3_900,
    });
    expect(entry!.fields).toMatchObject({
      from: 'waking',
      to: 'active',
      reason: 'a check was skipped while another report was on its way',
      skipped_at: '2026-10-27T08:30:03.900Z',
    });
  });

  it('logs nothing for the first report or when nothing moved', () => {
    const times = { checkedAt: t0, sentAt: t0, skippedAt: null };
    expect(sessionChangeEntries(null, report(1, 'active'), times)).toEqual([]);
    expect(
      sessionChangeEntries(sessionsSent(report(1, 'active')), report(2, 'active'), times)
    ).toEqual([]);
  });
});

describe('sessions_running', () => {
  // Seen on a test box: an agent parked with 6 placements, reported as 6 running,
  // so a cloud machine that had ever chatted never read as idle to Core's sweep.
  it('counts only awake sessions, so a parked box reports 0', () => {
    const placements = { s1: 'r1', s2: 'r2', s3: 'r3' };
    const at = (sessions: Record<string, 'active' | 'waking' | 'parked'>) =>
      ({ ...health('connected'), placements, sessions }) as NonNullable<AgentObservation['health']>;
    expect(awakeSessions(at({ s1: 'parked', s2: 'parked', s3: 'parked' }), 3)).toBe(0);
    expect(awakeSessions(at({ s1: 'parked', s2: 'active', s3: 'waking' }), 3)).toBe(2);
  });

  it('counts every placement for a host that does not say where its sessions stand', () => {
    expect(awakeSessions(health('connected')!, 2)).toBe(2);
  });
});

describe('sessionStateOf', () => {
  const withSessions = (
    sessions: Record<string, 'active' | 'waking' | 'parked'> | undefined,
    alive = true
  ) =>
    observed({
      alive,
      health: {
        ...health('connected'),
        ...(sessions ? { sessions } : {}),
      } as AgentObservation['health'],
    });

  it('reports the most awake session: waking, then active, then parked', () => {
    expect(sessionStateOf(withSessions({ a: 'parked', b: 'active', c: 'waking' }))).toBe('waking');
    expect(sessionStateOf(withSessions({ a: 'parked', b: 'active' }))).toBe('active');
    expect(sessionStateOf(withSessions({ a: 'parked', b: 'parked' }))).toBe('parked');
  });

  it('reports nothing when the watcher is not live, has no sessions, or is too old to say', () => {
    expect(sessionStateOf(withSessions({ a: 'active' }, false))).toBeNull();
    expect(sessionStateOf(withSessions({}))).toBeNull();
    expect(sessionStateOf(withSessions(undefined))).toBeNull();
  });
});

describe('a resting agent', () => {
  const resting: RestState = { kind: 'resting', sessions: ['session-a', 'session-b'] };
  const waking: RestState = { kind: 'waking', sessions: ['session-a', 'session-b'] };
  const stoppedHost = observed({ alive: false, health: null });

  function mapRest(
    observation: AgentObservation,
    rest: Parameters<typeof mapAgentProcess>[0]['rest'],
    options: {
      rowValue?: AgentRow | null;
      assigned?: AgentAssignment;
      streamCarries?: boolean;
    } = {}
  ) {
    return mapAgentProcess({
      assignment: options.assigned ?? entry(),
      row: options.rowValue === undefined ? row() : options.rowValue,
      observation,
      relayAttached: false,
      nowMs: NOW,
      rest,
      streamCarries: options.streamCarries ?? true,
    });
  }

  it('reports running, never stopped or crashed, attached while Switch has it on the stream', () => {
    // Without resting, the same stopped host maps to crashed.
    expect(map(stoppedHost)).toMatchObject({ process: 'crashed' });
    expect(mapRest(stoppedHost, resting)).toEqual({ process: 'running', attached: true });
    expect(mapRest(stoppedHost, resting, { streamCarries: false })).toEqual({
      process: 'running',
      attached: false,
    });
  });

  it('shows a failed start as failed, whatever resting says', () => {
    const failed = row({
      failure: { revision: 2, reason: 'internal', detail: 'The shared host launcher failed' },
    });
    expect(mapRest(stoppedHost, waking, { rowValue: failed })).toMatchObject({
      process: 'failed',
      reason: 'internal',
    });
    expect(mapRest(stoppedHost, resting, { rowValue: failed })).toMatchObject({
      process: 'failed',
    });
  });

  it('shows an agent its owner stopped as stopped', () => {
    expect(
      mapRest(stoppedHost, resting, { assigned: entry({ desired_state: 'stopped' }) })
    ).toEqual({ process: 'stopped', attached: false });
  });

  it('reports running while woken and its host is not connected yet, then the host’s own state', () => {
    expect(mapRest(stoppedHost, waking)).toEqual({ process: 'running', attached: true });
    expect(mapRest(observed({ alive: true, health: health('connecting') }), waking)).toEqual({
      process: 'running',
      attached: true,
    });
    expect(mapRest(observed({ alive: true, health: health('connected') }), waking)).toMatchObject({
      process: 'running',
      since: '2026-01-01T11:30:00Z',
    });
  });

  describe('in the report', () => {
    let dir: string;
    let store: ControllerStore;
    beforeEach(() => {
      dir = mkdtempSync(join(tmpdir(), 'controller-rest-status-'));
      store = ControllerStore.open(join(dir, 'controller.db'));
    });
    afterEach(() => {
      store.close();
      rmSync(dir, { recursive: true, force: true });
    });

    async function collect(
      rest: Parameters<typeof mapAgentProcess>[0]['rest'],
      observation: AgentObservation
    ) {
      const runtime = new FakeRuntime();
      const providers = new ProviderStatuses({
        providers: REGISTERED_PROVIDERS,
        box: true,
        locator: new FakeLocator(),
        runtime,
        sealed: null,
        probeCwd: dir,
        now: () => NOW,
        log: silentLogger,
        onChange: () => {},
      });
      const collector = new StatusCollector({
        context: () => ({ dataDir: dir, workspaces: join(dir, 'workspaces'), policy: null }),
        box: true,
        store,
        runtime,
        providers,
        tools: async () => [],
        attached: () => false,
        rest: () => rest ?? null,
        streamCarries: () => true,
        dataDir: dir,
        workspacesDir: join(dir, 'workspaces'),
        deviceId: null,
        version: '0.1.0',
        updatedBy: 'self',
        supervised: false,
        deliversSecrets: false,
        now: () => NOW,
      });
      store.recordApplied('agent-1', 2, '2026-01-01T11:00:00Z');
      runtime.agents.set('agent-1', observation);
      return collector.collect({ revision: 7, agents: [entry()] });
    }

    it('reads as parked with its sessions, counts 0 awake, and changes nothing a reconcile is decided on', async () => {
      const parked = await collect(
        null,
        observed({
          alive: true,
          health: {
            ...health('connected')!,
            sessions: { 'session-a': 'parked', 'session-b': 'parked' },
          },
        })
      );
      const asleep = await collect(resting, stoppedHost);
      expect(statusReportSchema.safeParse({ ...asleep, seq: 1 }).success).toBe(true);
      expect(asleep.agents[0]).toMatchObject({
        process: 'running',
        attached: true,
        session: 'parked',
        sessions: { active: 2, ids: ['session-a', 'session-b'] },
      });
      expect(asleep.machine.sessions_running).toBe(0);
      expect(asleep.agents[0]!.reason).toBeUndefined();
      expect(asleep.agents[0]!.process).toBe(parked.agents[0]!.process);
      expect(asleep.agents[0]!.sessions).toEqual(parked.agents[0]!.sessions);
    });

    it('reads as waking and counts it awake while its host comes back, so the box is not stopped mid-wake', async () => {
      const report = await collect(waking, stoppedHost);
      expect(report.agents[0]).toMatchObject({ process: 'running', session: 'waking' });
      expect(report.machine.sessions_running).toBe(1);
    });
  });
});

describe('the words for a given key its provider refused', () => {
  it('names OpenCode Go only for an OpenCode Go key, OpenCode’s or Pi’s', () => {
    expect(loginRejected('pi', 'rejected', 'OpenCode Go')).toContain("OpenCode Go didn't accept");
    expect(loginRejected('pi', 'unsubscribed')).toContain('no OpenCode Go subscription');
    expect(loginRejected('opencode', 'rejected')).toContain("OpenCode Go didn't accept");
    // A model provider's key, for Pi or OpenCode, is that model provider's.
    expect(loginRejected('pi', 'rejected', 'Anthropic')).toContain("Anthropic didn't accept");
    expect(loginRejected('opencode', 'rejected', 'OpenRouter')).toContain(
      "OpenRouter didn't accept"
    );
  });

  it("says a model Bedrock doesn't serve in the login's region is the trouble, not the key", () => {
    const said = loginRejected('qwen', 'no_model', 'Amazon Bedrock');
    expect(said).toContain("isn't served in this login's region");
    expect(said).not.toContain("didn't accept this key");
  });

  it('says why a sign-in Pi or Cline was given is not used when it holds no ChatGPT sign-in', () => {
    for (const provider of ['pi', 'cline'])
      expect(unusableLoginMessage({ provider, kind: 'auth-json', credential: '{}' })).toContain(
        'ChatGPT sign-in'
      );
    expect(
      unusableLoginMessage({ provider: 'antigravity', kind: 'api-key', credential: 'key' })
    ).toContain('Gemini API key');
  });
});
