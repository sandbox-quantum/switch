import { pieceOf, pieceSize } from '@switch-console/agent-providers';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  AccessTokens,
  ControllerApiError,
  ControllerClient,
  enroll,
  isCredentialRefused,
  isRevoked,
  isTakenOver,
  isUpgradeRequired,
  normalizeServerUrl,
  PROTOCOL_HEADER,
  SkillPieceError,
} from './api';
import { ConfigurationError } from './errors';
import { silentLogger } from './log';
import { type Assignment, controllerConnectionRequestSchema } from './schemas';
import { FakeCore } from './testing/fake-core';

let core: FakeCore;
let clock: number;

beforeEach(async () => {
  core = new FakeCore();
  await core.start();
  clock = Date.now();
});

afterEach(async () => {
  await core.stop();
});

function client(credential = core.credential) {
  const tokens = new AccessTokens({
    fetch,
    server: core.url,
    controllerId: core.controllerId,
    credential: async () => credential,
    now: () => clock,
    log: silentLogger,
  });
  return {
    tokens,
    client: new ControllerClient({
      fetch,
      server: core.url,
      controllerId: core.controllerId,
      version: '0.1.0',
      tokens,
      openWebSocket: core.openWebSocket,
    }),
  };
}

const assignment: Assignment = {
  revision: 2,
  agents: [
    {
      agent_id: 'agent-1',
      revision: 1,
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
    },
  ],
};

describe('normalizeServerUrl', () => {
  it('accepts https and loopback http, without a trailing slash', () => {
    expect(normalizeServerUrl('https://switch.example.com/')).toBe('https://switch.example.com');
    expect(normalizeServerUrl('https://switch.example.com/bridge/')).toBe(
      'https://switch.example.com/bridge'
    );
    expect(normalizeServerUrl('http://127.0.0.1:8000')).toBe('http://127.0.0.1:8000');
    expect(normalizeServerUrl('http://localhost:8000')).toBe('http://localhost:8000');
  });

  it('refuses plain http to another host, credentials in the URL, and non-URLs', () => {
    expect(() => normalizeServerUrl('http://switch.example.com')).toThrow(/https/);
    expect(() => normalizeServerUrl('https://user:pw@switch.example.com')).toThrow(/credentials/);
    expect(() => normalizeServerUrl('https://switch.example.com/?x=1')).toThrow(/query/);
    expect(() => normalizeServerUrl('switch.example.com')).toThrow(/not a URL/);
  });

  it('refuses them as configuration errors, which a restart cannot fix', () => {
    expect(() => normalizeServerUrl('http://switch.example.com')).toThrow(ConfigurationError);
    expect(() => normalizeServerUrl('switch.example.com')).toThrow(ConfigurationError);
  });
});

describe('enroll', () => {
  it.each([
    ['an HTML page', '<html>Not Found</html>'],
    ['a framework 404', '{"detail":"Not Found"}'],
  ])('says a server answering 404 with %s is probably not the Switch API', async (_label, text) => {
    const notSwitch = async () => new Response(text, { status: 404 });
    const error = await enroll(notSwitch, 'https://switch.example.test', {
      proof: { kind: 'enrollment_code', code: 'swce_example' },
      controller: {
        kind: 'daemon',
        name: 'host',
        platform: { os: 'linux', arch: 'x64', os_version: '6.1' },
        version: '0.1.0',
      },
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ControllerApiError);
    expect(error).toMatchObject({ status: 404, code: 'not_switch_api', retryable: false });
    expect((error as Error).message).toContain(
      'https://switch.example.test has no enrollment route'
    );
    expect((error as Error).message).toContain('probably not the Switch API URL');
  });

  it('exchanges an enrollment code for an id and a credential', async () => {
    const result = await enroll(fetch, core.url, {
      proof: { kind: 'enrollment_code', code: core.enrollmentCode },
      controller: {
        kind: 'daemon',
        name: 'box',
        platform: { os: 'linux', arch: 'x64', os_version: '6.1' },
        version: '0.1.0',
      },
    });
    expect(result).toEqual({ controller_id: core.controllerId, credential: core.credential });
    const request = core.requests.at(-1)!;
    expect(request.headers[PROTOCOL_HEADER.toLowerCase()]).toBe('2');
    expect(request.headers['idempotency-key']).toBeTruthy();
  });

  it('surfaces a refused code as a typed error from the envelope', async () => {
    const error = await enroll(fetch, core.url, {
      proof: { kind: 'enrollment_code', code: 'wrong' },
      controller: {
        kind: 'daemon',
        name: 'box',
        platform: { os: 'linux', arch: 'x64', os_version: '6.1' },
        version: '0.1.0',
      },
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ControllerApiError);
    expect(error).toMatchObject({ status: 400, code: 'enrollment_code_invalid', retryable: false });
  });
});

describe('access tokens', () => {
  it('exchanges once and reuses the token', async () => {
    const { client: api } = client();
    await api.putStatus(statusReport());
    await api.pendingOperations();
    expect(core.tokensIssued).toBe(1);
    const authorization = core.requests.at(-1)!.headers.authorization;
    expect(authorization).toBe('Bearer access-token-1');
  });

  it('refreshes once 80% of the lifetime has passed', async () => {
    core.tokenLifetimeMs = 100_000;
    const { client: api } = client();
    await api.pendingOperations();
    clock += 79_000;
    await api.pendingOperations();
    expect(core.tokensIssued).toBe(1);
    clock += 2_000;
    await api.pendingOperations();
    expect(core.tokensIssued).toBe(2);
  });

  it('shares one exchange between concurrent callers', async () => {
    const { tokens } = client();
    const [a, b] = await Promise.all([tokens.get(), tokens.get()]);
    expect(a).toBe(b);
    expect(core.tokensIssued).toBe(1);
  });

  it('exchanges again and retries once when a token is refused', async () => {
    const { client: api } = client();
    await api.pendingOperations();
    core.expireTokens();
    await expect(api.pendingOperations()).resolves.toEqual([]);
    expect(core.tokensIssued).toBe(2);
  });

  it('gives up after the retry is refused too', async () => {
    const { client: api } = client();
    core.scripted.push(
      ...[1, 2].map(() => ({
        method: 'GET',
        path: `/v1/management/controllers/${core.controllerId}/operations`,
        status: 401,
        body: { error: { code: 'token_expired', message: 'expired', retryable: true } },
      }))
    );
    await expect(api.pendingOperations()).rejects.toMatchObject({ code: 'token_expired' });
    expect(core.tokensIssued).toBe(2);
  });

  it('does not retry a revoked controller', async () => {
    const { client: api } = client();
    await api.pendingOperations();
    core.revoked = true;
    await expect(api.pendingOperations()).rejects.toMatchObject({
      status: 401,
      code: 'controller_revoked',
    });
    expect(core.tokensIssued).toBe(1);
  });

  it('reports a wrong credential from the exchange', async () => {
    const { client: api } = client('not-the-credential');
    await expect(api.pendingOperations()).rejects.toMatchObject({ code: 'invalid_credential' });
  });
});

describe('assignment', () => {
  it('returns the assignment with its ETag, then 304 for the same ETag', async () => {
    core.setAssignment(assignment);
    const { client: api } = client();
    const first = await api.assignment(null);
    expect(first).toEqual({ kind: 'changed', assignment, etag: '"2"' });
    const second = await api.assignment('"2"');
    expect(second).toEqual({ kind: 'unchanged' });
    expect(core.requests.at(-1)!.headers['if-none-match']).toBe('"2"');
    core.setAssignment({ ...assignment, revision: 3 });
    expect(await api.assignment('"2"')).toMatchObject({ kind: 'changed', etag: '"3"' });
  });

  it('refuses an assignment that does not match the protocol', async () => {
    const { client: api } = client();
    core.scripted.push({
      method: 'GET',
      path: `/v1/management/controllers/${core.controllerId}/assignment`,
      status: 200,
      body: { revision: 'three', agents: [] },
    });
    await expect(api.assignment(null)).rejects.toMatchObject({ code: 'invalid_response' });
  });
});

describe('errors', () => {
  it('reads code, retryable and retry_after_s from the envelope', async () => {
    const { client: api } = client();
    core.scripted.push({
      method: 'GET',
      path: `/v1/management/controllers/${core.controllerId}/operations`,
      status: 503,
      body: { error: { code: 'internal', message: 'busy', retryable: true, retry_after_s: 7 } },
    });
    const error = await api.pendingOperations().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ControllerApiError);
    expect(error).toMatchObject({
      status: 503,
      code: 'internal',
      message: 'busy',
      retryable: true,
      retryAfterS: 7,
    });
  });

  it('still raises on a response without an envelope', async () => {
    const { client: api } = client();
    core.scripted.push({
      method: 'GET',
      path: `/v1/management/controllers/${core.controllerId}/operations`,
      status: 502,
      body: 'bad gateway',
    });
    await expect(api.pendingOperations()).rejects.toMatchObject({
      status: 502,
      code: 'internal',
      retryable: true,
    });
  });
});

// Core answers 403 `workspace_not_enabled` when agent management isn't on for
// the controller's workspace (`management_tenant_ids`). A code this controller
// doesn't know is a plain refusal: raised as it came, not retried with a new
// token, and never read as revoked, replaced, taken over or too old.
describe('a refusal code the controller does not know', () => {
  const refusal = {
    error: {
      code: 'workspace_not_enabled',
      message: "Agent management isn't turned on for this workspace on this server.",
      retryable: false,
    },
  };

  it('is raised as it came, with no second token exchange', async () => {
    const { client: api } = client();
    await api.pendingOperations();
    core.scripted.push({
      method: 'GET',
      path: `/v1/management/controllers/${core.controllerId}/operations`,
      status: 403,
      body: refusal,
    });
    const error = await api.pendingOperations().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ControllerApiError);
    expect(error).toMatchObject({ status: 403, code: 'workspace_not_enabled', retryable: false });
    expect(core.tokensIssued).toBe(1);
    for (const terminal of [isRevoked, isCredentialRefused, isTakenOver, isUpgradeRequired])
      expect(terminal(error)).toBe(false);
  });

  it('is raised as it came from enrollment too', async () => {
    core.scripted.push({
      method: 'POST',
      path: '/v1/management/controllers/enroll',
      status: 403,
      body: refusal,
    });
    await expect(
      enroll(fetch, core.url, {
        proof: { kind: 'enrollment_code', code: 'swce_x' },
        controller: {
          kind: 'daemon',
          name: 'box',
          platform: { os: 'linux', arch: 'x64', os_version: '6.1' },
          version: '0.1.0',
        },
      })
    ).rejects.toMatchObject({ status: 403, code: 'workspace_not_enabled' });
  });
});

describe('the controller connection', () => {
  it('opens a connection declaring itself and its cursors, then attaches its socket', async () => {
    core.setAssignment(assignment);
    const { client: api } = client();
    const signal = new AbortController().signal;
    const opened = await api.openConnection({ 'agent-1': 41, 'agent-2': 'head' }, signal);
    expect(opened.agents).toEqual(['agent-1']);
    const sent = core.requests.at(-1)!;
    expect(controllerConnectionRequestSchema.parse(sent.body)).toEqual({
      client: 'switch-agent-controller',
      client_version: '0.1.0',
      cursors: { 'agent-1': 41, 'agent-2': 'head' },
    });
    const { socket } = await api.openSocket({
      connectionId: opened.connection_id,
      generation: opened.generation,
    });
    await new Promise((resolve) => socket.addEventListener('message', resolve, { once: true }));
    const attach = core.requests.at(-1)!;
    socket.close(1000);
    expect(attach.method).toBe('WS');
    expect(attach.path).toBe(`/v1/controllers/${core.controllerId}/connection/ws`);
    expect(Object.fromEntries(new URLSearchParams(attach.search))).toEqual({
      connection_id: opened.connection_id,
      generation: String(opened.generation),
    });
    expect(attach.headers.authorization).toBe('Bearer access-token-1');
    expect(attach.headers['switch-controller-protocol']).toBe('2');
  });

  it('reads a refusal in the agent bridge’s own envelope', async () => {
    const { client: api } = client();
    core.scripted.push({
      method: 'POST',
      path: `/v1/controllers/${core.controllerId}/connection`,
      status: 409,
      body: { detail: { code: 'taken_over', message: 'someone else' } },
    });
    await expect(api.openConnection({}, new AbortController().signal)).rejects.toMatchObject({
      status: 409,
      code: 'taken_over',
      message: 'someone else',
    });
  });
});

describe('the machine', () => {
  it("changes the machine's name and description", async () => {
    const { client: c } = client();
    expect(await c.updateInfo({ name: 'build-box', description: 'The box' })).toEqual({
      id: core.controllerId,
      name: 'build-box',
      description: 'The box',
    });
    expect(await c.updateInfo({ description: null })).toMatchObject({ description: null });
    const sent = core.requests.filter((r) => r.method === 'PATCH');
    expect(sent.map((r) => r.body)).toEqual([
      { name: 'build-box', description: 'The box' },
      { description: null },
    ]);
  });

  it('says so when the server cannot rename from the controller', async () => {
    core.scripted.push({
      method: 'PATCH',
      path: `/v1/management/controllers/${core.controllerId}`,
      status: 405,
      body: { detail: 'Method Not Allowed' },
    });
    const error = await client()
      .client.updateInfo({ name: 'x' })
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ControllerApiError);
    expect(error).toMatchObject({ status: 405, code: 'not_supported' });
  });
});

describe('the restart notice', () => {
  const path = () =>
    `/v1/management/controllers/${core.controllerId}/agents/agent-1/restart-notice`;

  it('asks Switch to post the line for a turn, and sends no text of its own', async () => {
    core.scripted.push({ method: 'POST', path: path(), status: 200, body: { event_id: '$n' } });
    const outcome = await client().client.restartNotice('agent-1', {
      roomId: 'room-1',
      threadId: '$thread',
      turnId: 'cut-off',
    });
    expect(outcome).toBe('posted');
    expect(core.requests.filter((r) => r.path === path()).map((r) => r.body)).toEqual([
      { room_id: 'room-1', thread_id: '$thread', turn_id: 'cut-off' },
    ]);
  });

  it('answers unsupported from a server that predates the route', async () => {
    core.scripted.push({
      method: 'POST',
      path: path(),
      status: 404,
      body: { detail: 'Not Found' },
    });
    expect(
      await client().client.restartNotice('agent-1', {
        roomId: 'room-1',
        threadId: null,
        turnId: 'cut-off',
      })
    ).toBe('unsupported');
  });

  it("raises Switch's own refusal, such as an agent this controller doesn't run", async () => {
    core.scripted.push({
      method: 'POST',
      path: path(),
      status: 404,
      body: {
        error: {
          code: 'not_found',
          message: 'No agent of this controller has that id.',
          retryable: false,
        },
      },
    });
    const error = await client()
      .client.restartNotice('agent-1', { roomId: 'room-1', threadId: null, turnId: 'cut-off' })
      .catch((e: unknown) => e);
    expect(error).toMatchObject({ status: 404, code: 'not_found' });
  });
});

describe('the reset-refused notice', () => {
  const path = () => `/v1/management/controllers/${core.controllerId}/agents/agent-1/reset-refused`;

  it('asks Switch to tell the room a reset could not be done, and sends no text of its own', async () => {
    core.scripted.push({ method: 'POST', path: path(), status: 200, body: { event_id: '$n' } });
    const outcome = await client().client.resetRefused('agent-1', {
      roomId: 'room-1',
      threadId: '$thread',
      commandId: 'reset-1',
    });
    expect(outcome).toBe('posted');
    expect(core.requests.filter((r) => r.path === path()).map((r) => r.body)).toEqual([
      { room_id: 'room-1', thread_id: '$thread', command_id: 'reset-1' },
    ]);
  });

  it('answers unsupported from a server that predates the route, so the caller skips it quietly', async () => {
    core.scripted.push({
      method: 'POST',
      path: path(),
      status: 404,
      body: { detail: 'Not Found' },
    });
    expect(
      await client().client.resetRefused('agent-1', {
        roomId: 'room-1',
        threadId: null,
        commandId: 'reset-1',
      })
    ).toBe('unsupported');
  });
});

describe('operations', () => {
  it('lists, claims, renews and reports', async () => {
    const { client: api } = client();
    core.addOperation({
      id: 'op-1',
      kind: 'agent.restart',
      agent_id: 'agent-1',
      params: {},
      created_at: '2026-01-01T00:00:00Z',
    });
    expect((await api.pendingOperations()).map((op) => op.id)).toEqual(['op-1']);
    const claimed = await api.claimOperation('op-1');
    expect(claimed.lease_expires_at).toBeTruthy();
    await expect(api.claimOperation('op-1')).rejects.toMatchObject({
      status: 409,
      code: 'already_claimed',
    });
    expect(await api.operationProgress('op-1', { message: 'working' })).toBeNull();
    core.signInCodes.set('op-1', 'abc#def');
    expect(
      await api.operationProgress('op-1', {
        message: 'waiting',
        sign_in: { url: 'https://claude.ai/oauth/authorize', needs_code: true },
      })
    ).toEqual({ code: 'abc#def' });
    expect(await api.operationProgress('op-1', { message: 'checking' })).toBeNull();
    expect(core.progress.get('op-1')).toHaveLength(3);
    await api.operationResult('op-1', { outcome: 'succeeded' });
    expect(core.results.get('op-1')).toEqual({ outcome: 'succeeded' });
    expect(core.requests.at(-1)!.headers['idempotency-key']).toBe('result-op-1');
  });
});

function statusReport() {
  return {
    seq: 1,
    observed_at: new Date().toISOString(),
    controller: {
      version: '0.1.0',
      protocol: 2 as const,
      assignment_revision: 0,
      updated_by: 'self' as const,
    },
    machine: {
      platform: { os: 'linux', arch: 'x64', os_version: '6.1' },
      disk_free_bytes: 1,
      disk_total_bytes: 2,
      mem_free_bytes: 1,
      mem_total_bytes: 2,
      sessions_running: 0,
      sessions_max: 0,
      workspaces_dir: '/data/workspaces',
    },
    providers: [],
    tools: [],
    agents: [],
  };
}

describe('downloading a skill piece', () => {
  const piece = pieceOf({ name: 'runbook', content: '# Runbook\n', files: { 'a.md': 'a' } });
  const ref = { name: piece.name, digest: piece.digest, bytes: pieceSize(piece) };
  const body = (files: Map<string, Buffer>) =>
    JSON.stringify({
      name: piece.name,
      digest: piece.digest,
      files: [...files].map(([path, data]) => ({ path, bytes: data.toString('base64') })),
    });

  it('takes the piece its digest names', async () => {
    core.skillPieces.set(piece.digest, { body: body(new Map(piece.files)) });
    const got = await client().client.skillPiece('agent-1', ref);
    expect(got).toEqual({ name: piece.name, digest: piece.digest, files: piece.files });
  });

  it('reports a piece that came back as something else, or malformed, as a fetch failure', async () => {
    const other = new Map(piece.files);
    other.set('a.md', Buffer.from('b'));
    core.skillPieces.set(piece.digest, { body: body(other) });
    await expect(client().client.skillPiece('agent-1', ref)).rejects.toMatchObject({
      code: 'fetch_failed',
    });
    core.skillPieces.set(piece.digest, { body: '{"name": ' });
    await expect(client().client.skillPiece('agent-1', ref)).rejects.toMatchObject({
      code: 'fetch_failed',
    });
  });

  it('stops reading a body with no length once it passes what its index allows', async () => {
    core.skillPieces.set(piece.digest, { body: 'x'.repeat(200 * 1024), chunked: true });
    const refused = client().client.skillPiece('agent-1', ref);
    await expect(refused).rejects.toBeInstanceOf(SkillPieceError);
    await expect(refused).rejects.toMatchObject({ code: 'too_large' });
  });
});
