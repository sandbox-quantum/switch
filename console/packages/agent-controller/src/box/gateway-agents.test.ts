import { createServer, type IncomingHttpHeaders, request, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { ensureRelayCredentials } from '../controller';
import { silentLogger } from '../log';
import type { LocalRelay } from '../relay';
import type { GivenLogin } from '../sealed-logins';
import { fakeAccessToken, fakeChatgptSignIn, fakeOpenCodeSignIn } from '../testing/chatgpt-sign-in';
import { FakeRuntime } from '../testing/fake-runtime';
import { ChatgptTokenCache, ChatgptTokens } from './chatgpt-tokens';
import {
  foreignLogin,
  type GatewayDeps,
  gatewayEnvironment,
  gatewayProbe,
  resolveGateway,
} from './gateway-agents';
import { VertexTokenCache } from './gateway-logins';
import { ProviderGateway } from './provider-gateway';
import { standInSend } from './stand-in-upstream';
import { VertexTokens } from './vertex-tokens';

const AGENT = 'agent-1';

function given(revision: string, fields: Partial<GivenLogin> = {}): GivenLogin {
  return {
    status: 'connected',
    provider: 'claude',
    revision,
    kind: 'api-key',
    credential: `sk-ant-api03-REAL-${revision}`,
    ...fields,
  } as GivenLogin;
}

function fakeRelay(): LocalRelay {
  const registered = new Map<string, string>();
  let minted = 0;
  return {
    endpoint: 'http://127.0.0.1:43210',
    hubUrl: 'ws://127.0.0.1:43210/hub',
    isRegistered: (agentId: string, token: string) => registered.get(agentId) === token,
    register: (agentId: string, token: string) => void registered.set(agentId, token),
    mint: (agentId: string) => {
      const token = `swlr_${++minted}`;
      registered.set(agentId, token);
      return token;
    },
  } as unknown as LocalRelay;
}

/** A stand-in provider that records the key each call carried. */
let upstream: Server;
let upstreamUrl: string;
let seen: IncomingHttpHeaders[];

let runtime: FakeRuntime;
let relay: LocalRelay;
let deps: GatewayDeps;

async function startGateway(): Promise<GatewayDeps> {
  // The gateway calls the real provider URL; the stand-in answers it.
  const gateway = new ProviderGateway({ log: silentLogger, send: standInSend(() => upstreamUrl) });
  await gateway.start();
  gateway.setReady();
  return { gateway, vertex: new VertexTokenCache(), chatgpt: chatgptCache() };
}

/** What OpenAI's token endpoint answers in these tests; it is never really called. */
let tokenAnswer: { status: number; body: unknown };
let refreshes: number;

function chatgptCache(): ChatgptTokenCache {
  return new ChatgptTokenCache(
    (login) =>
      new ChatgptTokens(login, {
        save: null,
        log: silentLogger,
        post: async () => {
          refreshes += 1;
          return tokenAnswer;
        },
      })
  );
}

/** Calls the gateway as the agent's CLI would; resolves with the status. */
function callAs(gw: GatewayDeps, token: string): Promise<number> {
  return new Promise((resolve, reject) => {
    const req = request(`${gw.gateway.endpoint}/v1/messages`, {
      method: 'POST',
      headers: { 'x-api-key': token, 'content-type': 'application/json' },
    });
    req.on('response', (res) => {
      res.resume();
      res.on('end', () => resolve(res.statusCode ?? 0));
    });
    req.on('error', reject);
    req.end('{}');
  });
}

beforeEach(async () => {
  seen = [];
  refreshes = 0;
  tokenAnswer = { status: 400, body: { error: 'invalid_grant' } };
  upstream = createServer((req, res) => {
    seen.push(req.headers);
    req.resume();
    req.on('end', () => {
      res.writeHead(200);
      res.end('{}');
    });
  });
  await new Promise<void>((resolve) => upstream.listen(0, '127.0.0.1', resolve));
  upstreamUrl = `http://127.0.0.1:${(upstream.address() as AddressInfo).port}`;
  runtime = new FakeRuntime();
  relay = fakeRelay();
  deps = await startGateway();
});

afterEach(async () => {
  await deps.gateway.close();
  upstream.closeAllConnections();
  await new Promise<void>((resolve) => upstream.close(() => resolve()));
});

/** In box mode with the gateway on, as the box controller passes it (`BoxController.frontLogin`). */
const ensure = (
  login: GivenLogin | null,
  gw: GatewayDeps = deps,
  agentId = AGENT,
  owner?: string
) =>
  ensureRelayCredentials(agentId, login, {
    runtime,
    relay,
    log: silentLogger,
    controllerId: 'controller-1',
    box: { front: (id, current, saved) => resolveGateway(id, owner, current, saved, gw) },
  });

/** Calls the ChatGPT backend through the gateway as Codex would; resolves with the status. */
function callCodexAs(gw: GatewayDeps, token: string): Promise<number> {
  return new Promise((resolve, reject) => {
    const req = request(`${gw.gateway.endpoint}/backend-api/codex/responses`, {
      method: 'POST',
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    });
    req.on('response', (res) => {
      res.resume();
      res.on('end', () => resolve(res.statusCode ?? 0));
    });
    req.on('error', reject);
    req.end('{}');
  });
}

describe('a gateway-backed login', () => {
  it('is never written to the credentials file: only the opaque token is', async () => {
    await ensure(null);
    // Given where it had none: nothing to wait for, so the host restarts at once.
    expect(await ensure(given('1'))).toBe('given');
    const file = runtime.credentials.get(AGENT)!;
    expect(file.providerLogin).toBeNull();
    expect(file.gateway).toMatchObject({ provider: 'claude', kind: 'api-key', revision: '1' });
    expect(file.gateway!.token.startsWith('swpg_')).toBe(true);
    expect(JSON.stringify(file)).not.toContain('REAL');
    // The token works, and the provider sees the real key.
    expect(await callAs(deps, file.gateway!.token)).toBe(200);
    expect(seen[0]!['x-api-key']).toBe('sk-ant-api03-REAL-1');
  });

  it('a new revision of the same kind is swapped in the gateway: same token, no restart', async () => {
    await ensure(given('1'));
    const token = runtime.credentials.get(AGENT)!.gateway!.token;
    expect(await ensure(given('2'))).toBe(false);
    expect(runtime.credentials.get(AGENT)!.gateway).toMatchObject({ token, revision: '2' });
    expect(await callAs(deps, token)).toBe(200);
    expect(seen.at(-1)!['x-api-key']).toBe('sk-ant-api03-REAL-2');
    expect(await ensure(given('2'))).toBe(false);
  });

  it('another kind of login gets a new token, and the host restarts for it', async () => {
    await ensure(given('1'));
    const old = runtime.credentials.get(AGENT)!.gateway!.token;
    expect(await ensure(given('2', { kind: 'setup-token', credential: 'sk-ant-oat01-REAL' }))).toBe(
      'login'
    );
    const record = runtime.credentials.get(AGENT)!.gateway!;
    expect(record.kind).toBe('setup-token');
    expect(record.token).not.toBe(old);
    expect(await callAs(deps, old)).toBe(401);
  });

  it('withdrawn: the token stops working at once, and the host restarts unasked', async () => {
    await ensure(given('1'));
    const token = runtime.credentials.get(AGENT)!.gateway!.token;
    expect(await ensure(null)).toBe('withdrawn');
    expect(runtime.credentials.get(AGENT)!.gateway).toBeUndefined();
    expect(runtime.credentials.get(AGENT)!.providerLogin).toBeNull();
    expect(await callAs(deps, token)).toBe(401);
  });

  it('a token saved before a controller restart is honoured again, so a running host keeps working', async () => {
    await ensure(given('1'));
    const token = runtime.credentials.get(AGENT)!.gateway!.token;
    // The controller restarts: a new gateway, with no agents.
    await deps.gateway.close();
    deps = await startGateway();
    expect(await callAs(deps, token)).toBe(401);
    expect(await ensure(given('1'))).toBe(false);
    expect(await callAs(deps, token)).toBe(200);
  });
});

describe('a login the gateway can’t front', () => {
  it('isn’t handed to the agent at all: no plaintext login in the file, and no token', async () => {
    // A box keeps Antigravity's Google sign-in itself: a sign-in file given for it is no use there.
    const agy = given('1', { provider: 'antigravity', kind: 'auth-json', credential: 'agy-file' });
    await ensure(null);
    await ensure(agy);
    const file = runtime.credentials.get(AGENT)!;
    expect(file.providerLogin).toBeNull();
    expect(file.gateway).toBeUndefined();
    expect(JSON.stringify(file)).not.toContain('agy-file');
  });

  it('moving from a gateway-backed login to one it can’t front withdraws: the token stops at once', async () => {
    await ensure(given('1'));
    const token = runtime.credentials.get(AGENT)!.gateway!.token;
    const agy = given('2', { provider: 'antigravity', kind: 'auth-json', credential: 'agy-file' });
    expect(await ensure(agy)).toBe('withdrawn');
    expect(await callAs(deps, token)).toBe(401);
    expect(runtime.credentials.get(AGENT)!.gateway).toBeUndefined();
    expect(runtime.credentials.get(AGENT)!.providerLogin).toBeNull();
  });
});

describe('a key its provider’s agents hold on a box', () => {
  const copilot = (revision: string) =>
    given(revision, { provider: 'copilot', kind: 'api-key', credential: `github_pat_${revision}` });

  it('is written to the file as on a person’s own machine, with no gateway token', async () => {
    await ensure(null);
    expect(await ensure(copilot('1'))).toBe('given');
    const file = runtime.credentials.get(AGENT)!;
    expect(file.providerLogin).toMatchObject({ provider: 'copilot', revision: '1' });
    expect(file.gateway).toBeUndefined();
    expect(deps.gateway.has(AGENT)).toBe(false);
  });

  it('a new revision restarts the host for it, after the turn; withdrawn, at once', async () => {
    await ensure(copilot('1'));
    expect(await ensure(copilot('1'))).toBe(false);
    expect(await ensure(copilot('2'))).toBe('login');
    expect(await ensure(null)).toBe('withdrawn');
    expect(runtime.credentials.get(AGENT)!.providerLogin).toBeNull();
  });

  it('replacing a gateway-backed login stops its token at once', async () => {
    await ensure(given('1'));
    const token = runtime.credentials.get(AGENT)!.gateway!.token;
    expect(await ensure(copilot('2'))).toBe('login');
    expect(await callAs(deps, token)).toBe(401);
    expect(runtime.credentials.get(AGENT)!.gateway).toBeUndefined();
  });

  it('only as the kinds a box takes for it, and never another person’s', () => {
    const resolve = (login: GivenLogin, owner?: string) =>
      resolveGateway(AGENT, owner, login, null, deps);
    expect(resolve(copilot('1')).fileLogin).not.toBeNull();
    // Cursor's key is one too, beside the browser sign-in a box keeps; Kiro's isn't (no box runs Kiro).
    expect(resolve(given('1', { provider: 'cursor', credential: 'k' })).fileLogin).not.toBeNull();
    expect(resolve(given('1', { provider: 'kiro', credential: 'k' })).refused).toBe(true);
    expect(resolve(given('1', { provider: 'copilot', kind: 'auth-json' })).refused).toBe(true);
    expect(resolve({ ...copilot('1'), owner: 'someone' }, 'owner').refused).toBe(true);
  });
});

describe('the CLI environment', () => {
  it('names the gateway and the saved token, never the login', async () => {
    await ensure(given('1'));
    const record = runtime.credentials.get(AGENT)!.gateway!;
    const { env, codexConfig } = gatewayEnvironment(given('1'), record, deps)!;
    expect(codexConfig).toBeNull();
    expect(env).toMatchObject({
      ANTHROPIC_BASE_URL: deps.gateway.endpoint,
      ANTHROPIC_API_KEY: record.token,
    });
    expect(JSON.stringify(env)).not.toContain('REAL');
  });

  it('is null when the record is for another kind of login, or missing', async () => {
    await ensure(given('1'));
    const record = runtime.credentials.get(AGENT)!.gateway!;
    expect(gatewayEnvironment(given('1', { kind: 'setup-token' }), record, deps)).toBeNull();
    expect(gatewayEnvironment(given('1'), null, deps)).toBeNull();
  });

  it('gives Codex the gateway in its configuration, and only the token in its environment', async () => {
    const signIn = given('1', {
      provider: 'codex',
      kind: 'auth-json',
      credential: fakeChatgptSignIn({ expMs: Date.now() + 3_600_000, refresh: 'rt-REAL' }),
    });
    await ensure(signIn);
    const record = runtime.credentials.get(AGENT)!.gateway!;
    const { env, codexConfig } = gatewayEnvironment(signIn, record, deps)!;
    expect(env).toEqual({ OPENAI_API_KEY: record.token, CODEX_API_KEY: '' });
    expect(codexConfig).toContain(`base_url = "${deps.gateway.endpoint}/backend-api/codex"`);
    expect(codexConfig).toContain('env_key = "OPENAI_API_KEY"');
    expect(`${JSON.stringify(env)}${codexConfig}`).not.toContain('REAL');
  });
});

describe('a renewed Codex ChatGPT sign-in', () => {
  it('kept by Switch under a new revision, swaps nothing and restarts nothing', async () => {
    const first = given('1', {
      provider: 'codex',
      kind: 'auth-json',
      credential: fakeChatgptSignIn({ expMs: Date.now() + 3_600_000, refresh: 'rt-1' }),
    });
    await ensure(null);
    expect(await ensure(first)).toBe('given');
    const tokens = deps.chatgpt.for(first);
    // What Switch gives back after a save: the same sign-in, as an older or the same rotation.
    const kept = { ...first, revision: '2' };
    expect(await ensure(kept)).toBe(false);
    expect(deps.chatgpt.for(kept)).toBe(tokens);
    // A sign-in made afresh is another one.
    const fresh = given('3', {
      provider: 'codex',
      kind: 'auth-json',
      credential: fakeChatgptSignIn({ expMs: Date.now() + 3_600_000, refresh: 'rt-other' }),
    });
    await ensure(fresh);
    expect(deps.chatgpt.for(fresh)).not.toBe(tokens);
  });
});

describe('two people’s agents on one box', () => {
  const ADA = 'user-ada';
  const BO = 'user-bo';
  const signIn = (owner: string, marker: string, revision: string): GivenLogin =>
    given(revision, {
      provider: 'codex',
      kind: 'auth-json',
      owner,
      credential: fakeChatgptSignIn({
        expMs: Date.now() + 3_600_000,
        refresh: `rt-${marker}`,
        marker,
      }),
    });
  const adaLogin = signIn(ADA, 'ada', '1');
  const boLogin = signIn(BO, 'bo', '5');
  const tokenOf = (agentId: string) => runtime.credentials.get(agentId)!.gateway!.token;

  it('each get their own token, and each call carries their own person’s bearer', async () => {
    await ensure(adaLogin, deps, 'agent-ada', ADA);
    await ensure(boLogin, deps, 'agent-bo', BO);
    expect(tokenOf('agent-ada')).not.toBe(tokenOf('agent-bo'));
    expect(deps.chatgpt.for(adaLogin)).not.toBe(deps.chatgpt.for(boLogin));
    expect(await callCodexAs(deps, tokenOf('agent-ada'))).toBe(200);
    expect(await callCodexAs(deps, tokenOf('agent-bo'))).toBe(200);
    expect(seen.map((headers) => headers.authorization)).toEqual([
      `Bearer ${JSON.parse(adaLogin.credential).tokens.access_token}`,
      `Bearer ${JSON.parse(boLogin.credential).tokens.access_token}`,
    ]);
  });

  it('never fronts one person’s sign-in for another’s agent, and leaves the owner’s alone', async () => {
    await ensure(adaLogin, deps, 'agent-ada', ADA);
    const adaTokens = deps.chatgpt.for(adaLogin);
    // Bo's agent, never given a login of its own, is refused Ada's: no token at all.
    expect(await ensure(adaLogin, deps, 'agent-bo', BO)).toBe('relay');
    expect(runtime.credentials.get('agent-bo')!.gateway).toBeUndefined();
    expect(deps.gateway.has('agent-bo')).toBe(false);
    // Bo's agent holding a token for Bo's sign-in, then handed Ada's: its token stops working.
    await ensure(boLogin, deps, 'agent-bo', BO);
    const boToken = tokenOf('agent-bo');
    expect(await ensure(adaLogin, deps, 'agent-bo', BO)).toBe('withdrawn');
    expect(runtime.credentials.get('agent-bo')!.gateway).toBeUndefined();
    expect(await callCodexAs(deps, boToken)).toBe(401);
    // Ada's agent and sign-in carry on untouched.
    expect(deps.chatgpt.for(adaLogin)).toBe(adaTokens);
    expect(await callCodexAs(deps, tokenOf('agent-ada'))).toBe(200);
    expect(seen.map((headers) => headers.authorization)).toEqual([
      `Bearer ${JSON.parse(adaLogin.credential).tokens.access_token}`,
    ]);
  });

  it('only tells owners apart when the server names both', () => {
    expect(foreignLogin(BO, adaLogin)).toBe(true);
    expect(foreignLogin(ADA, adaLogin)).toBe(false);
    expect(foreignLogin(undefined, adaLogin)).toBe(false);
    expect(foreignLogin(BO, { ...adaLogin, owner: undefined })).toBe(false);
  });
});

describe('a probe of a login', () => {
  it('runs through the gateway with a short-lived token, never the login, and stops when done', async () => {
    const probe = (await gatewayProbe('probe-1', given('1'), deps)) as {
      env: Record<string, string>;
      done: () => void;
    };
    expect(JSON.stringify(probe.env)).not.toContain('REAL');
    const token = probe.env.ANTHROPIC_API_KEY!;
    expect(token.startsWith('swpg_')).toBe(true);
    expect(probe.env.ANTHROPIC_BASE_URL).toBe(deps.gateway.endpoint);
    expect(await callAs(deps, token)).toBe(200);
    expect(seen[0]!['x-api-key']).toBe('sk-ant-api03-REAL-1');
    // A probe is not an agent: the agent count and the agent's own token are untouched.
    expect(deps.gateway.counts().agents).toBe(0);
    probe.done();
    probe.done();
    expect(await callAs(deps, token)).toBe(401);
    expect(deps.gateway.probes()).toBe(0);
  });

  it('is null for a login the gateway can’t front', async () => {
    const cursor = given('1', { provider: 'cursor', kind: 'api-key', credential: 'cursor-key' });
    expect(await gatewayProbe('probe-2', cursor, deps)).toBeNull();
    expect(deps.gateway.probes()).toBe(0);
  });

  it('answers for an OpenCode ChatGPT sign-in itself, as for Codex', async () => {
    const live = given('1', {
      provider: 'opencode',
      kind: 'auth-json',
      credential: fakeOpenCodeSignIn({ expMs: Date.now() + 3_600_000 }),
    });
    expect(await gatewayProbe('probe-oc', live, deps)).toEqual({
      readiness: expect.objectContaining({ status: 'authenticated' }),
    });
    expect(deps.gateway.probes()).toBe(0);
  });

  it('answers for Codex itself, which reaches the gateway only through configuration', async () => {
    const live = given('1', {
      provider: 'codex',
      kind: 'auth-json',
      credential: fakeChatgptSignIn({ expMs: Date.now() + 3_600_000 }),
    });
    expect(await gatewayProbe('probe-3', live, deps)).toEqual({
      readiness: expect.objectContaining({ status: 'authenticated' }),
    });
    expect(refreshes).toBe(0);
    // Expired, and OpenAI refuses the refresh token: signed out, saying so.
    const stale = given('2', {
      provider: 'codex',
      kind: 'auth-json',
      credential: fakeChatgptSignIn({ expMs: Date.now() - 1000, refresh: 'rt-used' }),
    });
    expect(await gatewayProbe('probe-4', stale, deps)).toEqual({
      readiness: expect.objectContaining({
        status: 'unauthenticated',
        message: expect.stringContaining('Sign in again'),
      }),
    });
    // Expired, and renewed: signed in.
    tokenAnswer = { status: 200, body: { access_token: fakeAccessToken(Date.now() + 3_600_000) } };
    const renewed = given('3', {
      provider: 'codex',
      kind: 'auth-json',
      credential: fakeChatgptSignIn({ expMs: Date.now() - 1000, refresh: 'rt-fresh' }),
    });
    expect(await gatewayProbe('probe-5', renewed, deps)).toEqual({
      readiness: expect.objectContaining({ status: 'authenticated' }),
    });
    expect(deps.gateway.probes()).toBe(0);
  });
});

describe('a withdrawn Vertex login', () => {
  // Made-up values only, and a neutral project name.
  const VERTEX = JSON.stringify({
    v: 1,
    project: 'example-project',
    region: 'global',
    credentials: {
      type: 'authorized_user',
      client_id: 'c.apps.googleusercontent.com',
      client_secret: 's',
      refresh_token: 'r',
    },
  });

  it("leaves no cached Google tokens behind: the next login's tokens are made afresh", async () => {
    let made = 0;
    const vertex = new VertexTokenCache(() => {
      made += 1;
      return new VertexTokens(
        {
          type: 'authorized_user',
          client_id: 'c',
          client_secret: 's',
          refresh_token: 'r',
        } as never,
        { post: async () => ({ status: 200, body: { access_token: 'ya29.T', expires_in: 3600 } }) }
      );
    });
    const gw = new ProviderGateway({
      log: silentLogger,
      send: standInSend(() => 'http://127.0.0.1:1'),
    });
    const vertexDeps: GatewayDeps = { gateway: gw, vertex, chatgpt: chatgptCache() };
    const login = given('1', { kind: 'vertex', credential: VERTEX });
    const first = resolveGateway(AGENT, undefined, login, null, vertexDeps);
    expect(made).toBe(1);
    // The same revision again reuses the cache.
    resolveGateway(AGENT, undefined, login, first.record, vertexDeps);
    expect(made).toBe(1);
    // Withdrawn: the agent's route goes, and so do the cached tokens holding the opened login.
    expect(resolveGateway(AGENT, undefined, null, first.record, vertexDeps).change).toBe(
      'withdrawn'
    );
    vertex.for(login);
    expect(made).toBe(2);
  });
});

describe('Antigravity’s Vertex login moved to another project', () => {
  const vertexOn = (project: string) =>
    JSON.stringify({
      v: 1,
      project,
      region: 'global',
      credentials: {
        type: 'authorized_user',
        client_id: 'c.apps.googleusercontent.com',
        client_secret: 's',
        refresh_token: 'r',
      },
    });

  it('is swapped in place: the same token, no restart, and calls go to the new project', async () => {
    const chosen: URL[] = [];
    const gw = new ProviderGateway({
      log: silentLogger,
      send: standInSend(
        () => upstreamUrl,
        (url) => chosen.push(url)
      ),
    });
    await gw.start();
    gw.setReady();
    const vertex = new VertexTokenCache(
      () =>
        new VertexTokens(
          {
            type: 'authorized_user',
            client_id: 'c',
            client_secret: 's',
            refresh_token: 'r',
          } as never,
          {
            post: async () => ({ status: 200, body: { access_token: 'ya29.T', expires_in: 3600 } }),
          }
        )
    );
    const vertexDeps: GatewayDeps = { gateway: gw, vertex, chatgpt: chatgptCache() };
    const call = (token: string) =>
      new Promise<number>((resolve, reject) => {
        const req = request(`${gw.endpoint}/v1beta/models/gemini-3-flash:generateContent`, {
          method: 'POST',
          headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
        });
        req.on('response', (res) => {
          res.resume();
          res.on('end', () => resolve(res.statusCode ?? 0));
        });
        req.on('error', reject);
        req.end('{}');
      });
    try {
      const first = resolveGateway(
        AGENT,
        undefined,
        given('1', { provider: 'antigravity', kind: 'vertex', credential: vertexOn('project-a') }),
        null,
        vertexDeps
      );
      expect(first.change).toBe('given');
      const token = first.record!.token;
      expect(await call(token)).toBe(200);
      const moved = resolveGateway(
        AGENT,
        undefined,
        given('2', { provider: 'antigravity', kind: 'vertex', credential: vertexOn('project-b') }),
        first.record,
        vertexDeps
      );
      expect(moved.change).toBe(false);
      expect(moved.record).toMatchObject({ token, revision: '2' });
      expect(await call(token)).toBe(200);
      expect(chosen.map((url) => url.pathname)).toEqual([
        '/v1/projects/project-a/locations/global/publishers/google/models/gemini-3-flash:generateContent',
        '/v1/projects/project-b/locations/global/publishers/google/models/gemini-3-flash:generateContent',
      ]);
    } finally {
      await gw.close();
    }
  });
});
