import { randomBytes } from 'node:crypto';
import { request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import {
  type Environment,
  type HarnessAgentType,
  stripTrailingSlash,
  type SwitchEnv,
} from '../core/env.ts';
import { assertAllowed } from '../core/guard.ts';
import type { IssuedSecrets } from '../core/secrets.ts';

/**
 * Thin client for the two Switch HTTP surfaces the harness talks to, both served
 * by the same origin (`SWITCH_API_URL`):
 *
 * - the **agent bridge** at `/agents/...`, authenticated with either the
 *   registration token (to mint an agent) or an agent's own API key (to act as
 *   that agent);
 * - the **gateway** at `/gateway/...`, authenticated with the session cookie
 *   from `POST /gateway/auth/login`.
 *
 * Every request passes the read-only guard first (`core/guard.ts`).
 *
 * Only endpoints this harness has actually exercised against a live server are
 * modelled here; see README.md for the verified request/response shapes.
 */

/** Who receives what a removed workspace member owned there. */
export interface WorkspaceMemberHeir {
  user_id: string;
  name: string;
  email: string;
}

export interface AgentRef {
  id: string;
  name: string;
}

export interface RegisteredAgent extends AgentRef {
  apiKey: string;
}

export interface RoomSummary {
  id: string;
  name: string;
  createdAt: string;
  bridgeId: string | null;
  bridgeType: string | null;
  archived: boolean;
}

/** A room schedule as the gateway returns it. */
export interface RoomSchedule {
  id: string;
  agentIds: string[];
  text: string;
  paused: boolean;
  nextRunAt: string | null;
  lastRunAt: string | null;
}

export interface RoomDetail extends RoomSummary {
  externalChannelId: string | null;
  matrixRoomId: string | null;
  agentIds: string[];
}

/** The management API's agent definition (v1), as much of it as the harness sets. */
export interface ManagedAgentDefinition {
  provider: string;
  model: string | null;
  instructions: string;
  auto_mode: boolean;
  auto_approve: boolean;
  directory: string | null;
}

export interface AgentSummary {
  id: string;
  name: string;
  displayName: string | null;
  createdAt: string;
}

/** A room an agent is a member of, as the gateway lists an agent's rooms. */
export interface AgentRoomMembership {
  roomId: string;
  roomName: string;
  archived: boolean;
  status: string;
  roomRole: string | null;
}

interface RawAgentRoomMembership {
  room_id: string;
  room_name: string;
  archived: boolean;
  status: string;
  room_role: string | null;
}

function toAgentRoomMembership(row: RawAgentRoomMembership): AgentRoomMembership {
  return {
    roomId: row.room_id,
    roomName: row.room_name,
    archived: row.archived,
    status: row.status,
    roomRole: row.room_role,
  };
}

/**
 * One event off the agent-facing notification stream.
 *
 * The message text is **`payload.body`**, not a top-level `content` — an event
 * looks like:
 *
 * ```json
 * { "type": "message", "room_id": "…", "bridge_id": "…",
 *   "channel_type": "channel_public",
 *   "payload": { "addressed": true, "sender": "@switch-mattermost-…:localhost",
 *                "sender_name": "user", "message_id": "$…",
 *                "body": "@agent hello", "timestamp": 1788…, "thread_id": null,
 *                "attachments": [] } }
 * ```
 */
/** One row of `GET /gateway/tenants/{tenant_id}/usage`: an amount per metric, client and model. */
export interface UsageTotal {
  metric: string;
  clientId: string;
  clientName: string | null;
  model: string;
  amount: number;
}

export interface AgentEvent {
  type: string;
  room_id?: string;
  bridge_id?: string;
  channel_type?: string;
  payload?: {
    addressed?: boolean;
    sender?: string;
    sender_name?: string;
    message_id?: string;
    body?: string;
    timestamp?: number;
    thread_id?: string | null;
    attachments?: unknown[];
    [key: string]: unknown;
  };
  meta?: Record<string, unknown>;
  [key: string]: unknown;
}

/** The human-readable text of an event, or `''` when it carries none. */
export function eventText(event: AgentEvent): string {
  const body = event.payload?.body;
  return typeof body === 'string' ? body : '';
}

/** What a route answered to a probe: its status, and what it said its body was. */
/** How a held-open stream ended: the server ended it, or this client did. */
export interface StreamEnd {
  by: 'server' | 'client';
  /** A socket's close code; absent for a server-sent-events stream. */
  code?: number;
}

/** A stream or socket held open by the harness. */
export interface OpenStream {
  ended: Promise<StreamEnd>;
  close(): void;
}

/** A frame a held socket sent (`{event, data}`, with an `id` on an agent's events). */
export interface SocketFrame {
  event: string;
  data: Record<string, unknown>;
  id?: string | number;
}

/**
 * A connection socket, an agent's or a controller's, held open and answering
 * pings, so it stays connected until it is closed or the server ends it.
 */
export interface HeldSocket {
  /** The `connection_state` frame the socket opened with. */
  state: Record<string, unknown>;
  /** Every frame received, the opening one included, in order. */
  frames: SocketFrame[];
  ended: Promise<StreamEnd>;
  close(): void;
}

/** A socket the server refused with a `refused` frame. */
export class SocketRefused extends Error {
  readonly detail: Record<string, unknown>;

  constructor(path: string, detail: Record<string, unknown>) {
    super(`${path} refused: ${JSON.stringify(detail)}`);
    this.detail = detail;
  }
}

/** A controller enrolled by the harness, with its access token. */
export interface EnrolledController {
  id: string;
  accessToken: string;
}

/** A controller connection opened, for its socket to attach to. */
export interface ControllerConnection {
  connectionId: string;
  generation: number;
}

export interface RouteProbe {
  status: number;
  contentType: string;
  /** The `X-Request-Id` the request carried, which the server's log lines for it name; null untagged. */
  requestId: string | null;
}

export class SwitchHttpError extends Error {
  readonly status: number;
  readonly body: string;
  readonly method: string;
  readonly path: string;
  constructor(method: string, path: string, status: number, body: string) {
    super(`${method} ${path} -> ${status}: ${truncate(body, 400)}`);
    this.name = 'SwitchHttpError';
    this.status = status;
    this.body = body;
    this.method = method;
    this.path = path;
  }
}

/** An agent's addressing policy: anyone no rule matches is refused. */
export interface AddressingPolicy {
  rules: {
    rooms: '*' | string[];
    room_groups: '*' | string[];
    users: '*' | string[];
    agents: '*' | string[];
    owner: boolean;
    owner_agents: boolean;
    platform: boolean;
  }[];
}

/** Only the agent's owner, and the platform identities its owner claimed. */
export const OWNER_ONLY: AddressingPolicy = {
  rules: [
    {
      rooms: '*',
      room_groups: '*',
      users: [],
      agents: [],
      owner: true,
      owner_agents: false,
      platform: false,
    },
  ],
};

/** What a template run made. */
export interface TemplateRun {
  created_agents: {
    slot: string;
    agent_id: string;
    name: string;
    machine: { id: string; name: string };
    listening: boolean;
  }[];
  room: { room_id: string; room_name: string; failed_attachments: unknown[] };
}

/** A template run the server refused, having created nothing. */
export class TemplateRefusal extends Error {
  readonly problems: { slot: string; code: string; message: string }[];
  constructor(cause: SwitchHttpError, problems: { slot: string; code: string; message: string }[]) {
    super(cause.message, { cause });
    this.name = 'TemplateRefusal';
    this.problems = problems;
  }
}

/**
 * The reason code of a management API refusal (`{"error": {"code": …}}`), or
 * null when the error is not one.
 */
export function managementErrorCode(error: unknown): string | null {
  if (!(error instanceof SwitchHttpError)) return null;
  try {
    const parsed = JSON.parse(error.body) as { error?: { code?: unknown } };
    return typeof parsed.error?.code === 'string' ? parsed.error.code : null;
  } catch {
    return null;
  }
}

/** A FastAPI error body's `detail` when it is a string, else the body as it came. */
export function errorDetail(body: string): string {
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    return typeof parsed.detail === 'string' ? parsed.detail : body;
  } catch {
    return body;
  }
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

interface SwitchRequest {
  token?: string;
  cookie?: string;
  body?: unknown;
  timeoutMs?: number;
}

export interface OrganizationSummary {
  id: string;
  slug: string;
  name: string;
  role: string;
}

export interface WorkspaceMembership {
  id: string;
  slug: string;
  name: string;
  role: string;
  organization_role: string | null;
  organization_id: string | null;
  archived_at: string | null;
}

/** One of the organization's workspaces, as its Workspaces page lists it. */
export interface OrganizationWorkspace extends WorkspaceMembership {
  created_at: string;
  users: number;
  agents: number;
  rooms: number;
  admins: string[];
  can_archive: boolean;
  archive_blocked_reason: string | null;
  can_restore: boolean;
}

/** A workspace's message retention window; `message_retention_days: null` keeps messages forever. */
export interface RetentionPolicy {
  message_retention_days: number | null;
  updated_at: string | null;
  updated_by_user_id: string | null;
}

/** One row of `GET /gateway/tenants/{tenant_id}/private-channel-rooms`. */
export interface PrivateChannelRoom {
  room_id: string;
  name: string;
  bridge_id: string;
  channel_type: string | null;
  people: number;
  members_listed: boolean | null;
  cautions: string[];
  recommended: boolean;
}

/** One row of `GET /gateway/tenants/{tenant_id}/people`. `kind: 'member'` is someone taking part from Switch Console. */
export interface Person {
  id: string;
  kind: 'identity' | 'former' | 'member';
  username: string;
  platform: string;
  message_count: number;
}

export interface Erasure {
  id: string;
  state: 'queued' | 'running' | 'done' | 'failed';
  messages_deleted: number;
  error: string | null;
}

/** What the `invite_to_workspace` agent operation returns. */
export interface WorkspaceInvite {
  id: string;
  link: string;
  email: string | null;
  email_delivery: 'sent' | 'not_configured' | 'failed' | 'not_requested';
  role: string;
  expires_at: string;
  uses_remaining: number;
  workspace: string;
}

export class SwitchClient {
  private readonly apiUrl: string;
  /** The deployment-wide registration key; agents it registers belong to a bootstrap account. */
  private readonly registrationToken: string;
  private readonly adminEmail: string;
  private readonly adminPassword: string;
  private readonly environment: Environment;
  private readonly issued: IssuedSecrets;
  private gatewayCookie: string | null = null;
  // Shared with every client `as()` makes, so one scenario's requests carry
  // one tag, numbered without repeats, whichever user sent them.
  private tagging: { tag: string | null; count: number } = {
    tag: null,
    count: 0,
  };

  constructor(env: SwitchEnv, environment: Environment, issued: IssuedSecrets) {
    this.apiUrl = env.apiUrl;
    this.registrationToken = env.agentRegistrationToken;
    this.adminEmail = env.gatewayAdminEmail;
    this.adminPassword = env.gatewayAdminPassword;
    this.environment = environment;
    this.issued = issued;
  }

  // ── plumbing ──────────────────────────────────────────────────────────────

  /**
   * Tag every request from now on with `X-Request-Id: <tag>-<n>`, which the
   * server stamps on each log line it writes while serving it. `null` stops.
   */
  tagRequests(tag: string | null): void {
    this.tagging.tag = tag;
    this.tagging.count = 0;
  }

  /**
   * Every request names this client (`X-Switch-Client`), as Switch Console
   * does: the gateway's Origin check passes a cookie request without an
   * `Origin` only when it does, and Node sends no `Origin`. Then, while
   * tagging, `X-Request-Id: <tag>-<n>`.
   */
  private requestId(): Record<string, string> {
    const client = { 'X-Switch-Client': 'e2e' };
    if (this.tagging.tag === null) return client;
    this.tagging.count += 1;
    return { ...client, 'X-Request-Id': `${this.tagging.tag}-${this.tagging.count}` };
  }

  private async request<T>(method: string, path: string, init: SwitchRequest = {}): Promise<T> {
    return (await this.rawRequest(method, path, init)).parsed as T;
  }

  private async rawRequest(
    method: string,
    path: string,
    init: SwitchRequest
  ): Promise<{ parsed: unknown; response: Response }> {
    assertAllowed(this.environment, method, path);
    const headers: Record<string, string> = {
      Accept: 'application/json',
      ...this.requestId(),
    };
    if (init.token) headers.Authorization = `Bearer ${init.token}`;
    if (init.cookie) headers.Cookie = init.cookie;
    if (init.body !== undefined) headers['Content-Type'] = 'application/json';

    const response = await fetch(`${this.apiUrl}${path}`, {
      method,
      headers,
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
      redirect: 'manual',
      signal: AbortSignal.timeout(init.timeoutMs ?? 30_000),
    });

    if (!response.ok) {
      throw new SwitchHttpError(method, path, response.status, await response.text());
    }
    if (response.status === 204) return { parsed: undefined, response };
    const text = await response.text();
    return { parsed: text === '' ? undefined : JSON.parse(text), response };
  }

  /**
   * The status a request with no credential at all gets: no cookie, no bearer
   * key, no body. For the check that every route which takes a session refuses
   * a request without one.
   */
  async statusWithoutCredentials(method: string, path: string): Promise<RouteProbe> {
    return this.probe(method, path, null);
  }

  /**
   * What a request with this client's signed-in session, and no body, gets:
   * its status and content type. For the check that one workspace's member
   * is refused another workspace's resources.
   */
  async statusWithSession(method: string, path: string): Promise<RouteProbe> {
    return this.probe(method, path, await this.gatewayLogin());
  }

  /**
   * A gateway server-sent-events stream, opened with this client's session
   * and held open until the server ends it or `close` is called. Resolves
   * once the stream says `ready`, so it is known to be serving.
   */
  async openEventStream(path: string): Promise<OpenStream> {
    assertAllowed(this.environment, 'GET', path);
    const abort = new AbortController();
    const response = await fetch(`${this.apiUrl}${path}`, {
      headers: {
        Accept: 'text/event-stream',
        Cookie: await this.gatewayLogin(),
        ...this.requestId(),
      },
      redirect: 'manual',
      signal: abort.signal,
    });
    if (!response.ok || response.body === null) {
      throw new SwitchHttpError('GET', path, response.status, await response.text());
    }
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let read = '';
    while (!/^event: ready$/m.test(read)) {
      const { value, done } = await reader.read();
      if (done) throw new Error(`${path} ended before it said it was ready`);
      read += value;
    }
    const ended = (async (): Promise<StreamEnd> => {
      try {
        while (!(await reader.read()).done) {
          // Frames after `ready` are not read: only the end matters here.
        }
        return { by: 'server' };
      } catch (error) {
        if (abort.signal.aborted) return { by: 'client' };
        throw error;
      }
    })();
    return { ended, close: () => abort.abort() };
  }

  /**
   * The change socket (`WS /gateway/changes/ws`), opened with this client's
   * session and answering its pings, so only the server ends it. Resolves
   * once the socket says `hello`.
   */
  async openChangeSocket(): Promise<OpenStream> {
    const path = '/gateway/changes/ws';
    assertAllowed(this.environment, 'GET', path);
    const url = new URL(`${this.apiUrl}${path}`);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    // Node's WebSocket (undici) takes request headers, which the DOM type
    // does not declare: a cookie is how the gateway authenticates a socket.
    const Socket = WebSocket as unknown as new (
      url: string,
      init: { headers: Record<string, string> }
    ) => WebSocket;
    const socket = new Socket(url.toString(), {
      headers: { Cookie: await this.gatewayLogin(), ...this.requestId() },
    });
    let closedByClient = false;
    const ended = new Promise<StreamEnd>((resolve) => {
      socket.addEventListener('close', (event) =>
        resolve({ by: closedByClient ? 'client' : 'server', code: event.code })
      );
    });
    await new Promise<void>((resolve, reject) => {
      socket.addEventListener('message', (event) => {
        const frame = JSON.parse(String(event.data)) as { event: string };
        if (frame.event === 'hello') resolve();
        if (frame.event === 'ping') socket.send(JSON.stringify({ type: 'pong' }));
      });
      socket.addEventListener('error', () => reject(new Error(`${path} would not open`)));
      void ended.then((end) => reject(new Error(`${path} closed (${end.code}) before hello`)));
    });
    return {
      ended,
      close: () => {
        closedByClient = true;
        socket.close();
      },
    };
  }

  /**
   * Open the agent's connection socket (`WS /agents/{id}/connection/ws`) with
   * its API key, as connection `connectionId` (reused to reconnect), claiming
   * `rooms` before its stream starts. Answers every ping, so only the server
   * or `close` ends it. Resolves on the opening `connection_state` frame;
   * rejects if the server refuses the socket or closes it first.
   */
  async openAgentSocket(
    agent: RegisteredAgent,
    connectionId: string,
    rooms: readonly string[]
  ): Promise<HeldSocket> {
    const query: Record<string, string> = {
      connection_id: connectionId,
      scope: 'single',
      filter: 'addressed',
    };
    if (rooms.length > 0) query.rooms = rooms.join(',');
    return this.holdSocket(
      `/agents/${agent.id}/connection/ws`,
      query,
      { Authorization: `Bearer ${agent.apiKey}` },
      { type: 'pong' }
    );
  }

  /**
   * Enroll a Switch Console controller for the signed-in admin, as Console
   * does, and exchange its credential for an access token.
   */
  async enrollController(name: string): Promise<EnrolledController> {
    const enrolled = await this.gateway<{ controller_id: string; credential: string }>(
      'POST',
      '/management/controllers',
      {
        name,
        kind: 'console',
        platform: { os: 'linux', arch: 'x64', os_version: '6.1.0' },
        version: '0.1.0',
      }
    );
    const token = await this.request<{ access_token: string }>(
      'POST',
      `/v1/management/controllers/${enrolled.controller_id}/token`,
      { body: { credential: enrolled.credential } }
    );
    return { id: enrolled.controller_id, accessToken: token.access_token };
  }

  /** `DELETE /gateway/management/controllers/{id}`: revoke the controller. */
  async revokeController(controllerId: string): Promise<void> {
    await this.gateway('DELETE', `/management/controllers/${controllerId}`);
  }

  /**
   * The status `GET /v1/management/controllers/{id}/assignment` answers with,
   * as the controller: 200 while its token stands, 401 once it is revoked.
   */
  async controllerAssignmentStatus(controller: EnrolledController): Promise<number> {
    try {
      await this.request('GET', `/v1/management/controllers/${controller.id}/assignment`, {
        token: controller.accessToken,
      });
      return 200;
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      return error.status;
    }
  }

  /** The admin's controllers as the gateway lists them: `state` is `online`, `offline`, `unknown` or `revoked`. */
  async controllers(): Promise<{ id: string; state: string }[]> {
    return this.gateway('GET', '/management/controllers');
  }

  /**
   * `POST /v1/controllers/{id}/connection`: open the controller's connection,
   * taking over any it had, wherever that is held.
   */
  async openControllerConnection(controller: EnrolledController): Promise<ControllerConnection> {
    const opened = await this.request<{ connection_id: string; generation: number }>(
      'POST',
      `/v1/controllers/${controller.id}/connection`,
      { token: controller.accessToken, body: { cursors: {} } }
    );
    return { connectionId: opened.connection_id, generation: opened.generation };
  }

  /**
   * Attach the controller's socket (`WS /v1/controllers/{id}/connection/ws`)
   * to an opened connection, answering every ping with its beat. Resolves on
   * the opening `connection_state` frame; rejects if the attach is refused.
   */
  async openControllerSocket(
    controller: EnrolledController,
    connection: ControllerConnection
  ): Promise<HeldSocket> {
    return this.holdSocket(
      `/v1/controllers/${controller.id}/connection/ws`,
      { connection_id: connection.connectionId, generation: String(connection.generation) },
      { Authorization: `Bearer ${controller.accessToken}` },
      { type: 'pong', cursors: {} }
    );
  }

  /**
   * A WebSocket that answers each `ping` frame with `pong`, recording every
   * frame. Resolves on its opening `connection_state` frame; rejects on a
   * `refused` frame, or if it closes or fails first.
   */
  private async holdSocket(
    path: string,
    query: Record<string, string>,
    headers: Record<string, string>,
    pong: Record<string, unknown>
  ): Promise<HeldSocket> {
    assertAllowed(this.environment, 'GET', path);
    const url = new URL(`${this.apiUrl}${path}`);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    for (const [key, value] of Object.entries(query)) url.searchParams.set(key, value);
    const Socket = WebSocket as unknown as new (
      url: string,
      init: { headers: Record<string, string> }
    ) => WebSocket;
    const socket = new Socket(url.toString(), {
      headers: { ...headers, ...this.requestId() },
    });
    const frames: SocketFrame[] = [];
    let closedByClient = false;
    const ended = new Promise<StreamEnd>((resolve) => {
      socket.addEventListener('close', (event) =>
        resolve({ by: closedByClient ? 'client' : 'server', code: event.code })
      );
    });
    const state = await new Promise<Record<string, unknown>>((resolve, reject) => {
      socket.addEventListener('message', (event) => {
        const frame = JSON.parse(String(event.data)) as SocketFrame;
        frames.push(frame);
        if (frame.event === 'ping') socket.send(JSON.stringify(pong));
        if (frame.event === 'connection_state') resolve(frame.data);
        if (frame.event === 'refused') {
          reject(new SocketRefused(path, frame.data));
        }
      });
      socket.addEventListener('error', () => reject(new Error(`${path} would not open`)));
      void ended.then((end) =>
        reject(new Error(`${path} closed (${end.code}) before its connection_state`))
      );
    });
    return {
      state,
      frames,
      ended,
      close: () => {
        closedByClient = true;
        socket.close();
      },
    };
  }

  private async probe(method: string, path: string, cookie: string | null): Promise<RouteProbe> {
    if (method === 'WS') return this.upgradeProbe(path, cookie);
    assertAllowed(this.environment, method, path);
    const tag = this.requestId();
    const response = await fetch(`${this.apiUrl}${path}`, {
      method,
      headers: {
        Accept: 'application/json',
        ...(cookie === null ? {} : { Cookie: cookie }),
        ...tag,
      },
      redirect: 'manual',
      signal: AbortSignal.timeout(30_000),
    });
    await response.body?.cancel();
    return {
      status: response.status,
      contentType: response.headers.get('content-type') ?? '',
      requestId: tag['X-Request-Id'] ?? null,
    };
  }

  /**
   * A WebSocket route's answer to its opening handshake: `fetch` cannot send
   * an upgrade, so this is the raw HTTP request a client's socket starts with.
   * A refused handshake answers with an ordinary status (401 without a
   * session); an accepted one answers 101, and the socket is dropped at once.
   */
  private upgradeProbe(path: string, cookie: string | null): Promise<RouteProbe> {
    // The handshake is a GET, and a refused one changes nothing.
    assertAllowed(this.environment, 'GET', path);
    const tag = this.requestId();
    const url = new URL(`${this.apiUrl}${path}`);
    const send = url.protocol === 'https:' ? httpsRequest : httpRequest;
    return new Promise((resolve, reject) => {
      const request = send(url, {
        headers: {
          Connection: 'Upgrade',
          Upgrade: 'websocket',
          'Sec-WebSocket-Version': '13',
          'Sec-WebSocket-Key': randomBytes(16).toString('base64'),
          ...(cookie === null ? {} : { Cookie: cookie }),
          ...tag,
        },
        timeout: 30_000,
      });
      const requestId = tag['X-Request-Id'] ?? null;
      request.on('response', (response) => {
        response.resume();
        resolve({
          status: response.statusCode ?? 0,
          contentType: response.headers['content-type'] ?? '',
          requestId,
        });
      });
      request.on('upgrade', (response, socket) => {
        socket.destroy();
        resolve({ status: response.statusCode ?? 101, contentType: '', requestId });
      });
      request.on('timeout', () =>
        request.destroy(new Error(`No answer to the handshake on ${path}`))
      );
      request.on('error', reject);
      request.end();
    });
  }

  /**
   * The same server, signed in as someone else. Shares this client's record of
   * issued credentials, so the other session is scanned for too, and its
   * request tagging, so a scenario observing this client sees the other's
   * requests as its own.
   */
  as(email: string, password: string): SwitchClient {
    const other = new SwitchClient(
      {
        apiUrl: this.apiUrl,
        agentRegistrationToken: this.registrationToken,
        gatewayAdminEmail: email,
        gatewayAdminPassword: password,
      },
      this.environment,
      this.issued
    );
    other.tagging = this.tagging;
    return other;
  }

  /**
   * The same client, sending every request straight to replica `replica` of a
   * two-replica stack, which serves on port `8000 + replica`
   * (`scripts/replica.sh`), instead of through HAProxy. Shares the session,
   * the record of issued credentials and the request tagging.
   */
  at(replica: 1 | 2): SwitchClient {
    const url = new URL(this.apiUrl);
    url.port = String(8000 + replica);
    const other = new SwitchClient(
      {
        apiUrl: stripTrailingSlash(url.toString()),
        agentRegistrationToken: this.registrationToken,
        gatewayAdminEmail: this.adminEmail,
        gatewayAdminPassword: this.adminPassword,
      },
      this.environment,
      this.issued
    );
    other.tagging = this.tagging;
    other.gatewayCookie = this.gatewayCookie;
    return other;
  }

  /**
   * `POST /gateway/auth/signup` — a new account, made the way a person makes
   * one, and a client already signed in as it with the session signing up
   * opened. Sign-up puts the account in the server's default workspace as a
   * plain member. Its password and session go to the run's issued secrets.
   *
   * This is the only way the harness makes an account, so a server that
   * refuses sign-up fails here, saying what it needs.
   */
  async signUp(params: {
    email: string;
    password: string;
    displayName: string;
  }): Promise<{ id: string; client: SwitchClient }> {
    this.issued.record(params.password);
    let signedUp: { parsed: unknown; response: Response };
    try {
      signedUp = await this.rawRequest('POST', '/gateway/auth/signup', {
        body: {
          email: params.email,
          password: params.password,
          display_name: params.displayName,
        },
      });
    } catch (error) {
      if (error instanceof SwitchHttpError && (error.status === 403 || error.status === 429)) {
        throw new Error(
          `The server refused to sign up ${params.email} (${error.status}: ${errorDetail(error.body)}). ` +
            'The harness makes its own accounts by signing up, as a person does, so the server ' +
            'must allow it: GATEWAY_SIGNUP_ENABLED=true, with password sign-in on, no gateway ' +
            'OIDC sign-in and GATEWAY_SIGNUP_MODE=default_tenant, and GATEWAY_SIGNUP_MAX_PER_HOUR ' +
            'above what a run signs up. The ephemeral stack (scripts/ephemeral-stack.sh) starts ' +
            'its server that way.',
          { cause: error }
        );
      }
      throw error;
    }
    const cookie = sessionCookieFrom(signedUp.response);
    if (!cookie) throw new Error('Signing up returned no switch_auth cookie.');
    this.issued.record(cookie.slice('switch_auth='.length));
    const client = this.as(params.email, params.password);
    client.gatewayCookie = cookie;
    return { id: (signedUp.parsed as { id: string }).id, client };
  }

  /**
   * `POST /gateway/tenants` — create a workspace. The caller becomes its admin
   * and the server re-mints their session into it, so from here on this client
   * acts in the new workspace.
   */
  async createTenant(name: string): Promise<string> {
    const { parsed, response } = await this.rawRequest('POST', '/gateway/tenants', {
      cookie: await this.gatewayLogin(),
      body: { name },
    });
    const cookie = sessionCookieFrom(response);
    if (!cookie) throw new Error('Creating a workspace returned no switch_auth cookie for it.');
    this.issued.record(cookie.slice('switch_auth='.length));
    this.gatewayCookie = cookie;
    return (parsed as { id: string }).id;
  }

  /**
   * `POST /gateway/organizations` — create an organization with its first
   * workspace. The caller becomes its organization admin and the workspace's
   * admin, and the server re-mints their session into the workspace, so from
   * here on this client acts there.
   */
  async createOrganization(name: string): Promise<{
    organization: OrganizationSummary;
    workspace: WorkspaceMembership;
  }> {
    const { parsed, response } = await this.rawRequest('POST', '/gateway/organizations', {
      cookie: await this.gatewayLogin(),
      body: { name },
    });
    const cookie = sessionCookieFrom(response);
    if (!cookie)
      throw new Error('Creating an organization returned no switch_auth cookie for its workspace.');
    this.issued.record(cookie.slice('switch_auth='.length));
    this.gatewayCookie = cookie;
    return parsed as {
      organization: OrganizationSummary;
      workspace: WorkspaceMembership;
    };
  }

  /** `GET /gateway/organizations/current/audit-events` — the organization's audit log, newest first; organization admin only. */
  async organizationAuditEvents(): Promise<
    {
      action: string;
      actor_user_id: string | null;
      target_id: string | null;
      details: Record<string, unknown> | null;
    }[]
  > {
    return this.gateway('GET', '/organizations/current/audit-events');
  }

  /** `GET /gateway/organizations/current/issues` — what the organization's admins have left to fix; organization admin only. */
  async organizationIssues(): Promise<
    { kind: string; workspace_id: string | null; workspace_name: string | null; agents: string[] }[]
  > {
    return this.gateway('GET', '/organizations/current/issues');
  }

  /** `GET /gateway/organizations/current/guardrails` — the Switch Trust policy the organization connected; organization admin only. */
  async organizationGuardrails(): Promise<{
    connected: boolean;
    policy_id: string | null;
    policy_name: string | null;
  }> {
    return this.gateway('GET', '/organizations/current/guardrails');
  }

  /** `DELETE /gateway/organizations/current/guardrails` — disconnect the organization's Switch Trust policy. */
  async disconnectOrganizationGuardrails(): Promise<{ connected: boolean }> {
    return this.gateway('DELETE', '/organizations/current/guardrails');
  }

  /** `GET /gateway/organizations/current` — the current workspace's organization and the caller's role there. */
  async currentOrganization(): Promise<{
    id: string;
    name: string;
    role: string | null;
  }> {
    return this.gateway('GET', '/organizations/current');
  }

  /** `GET /gateway/organizations` — the caller's organizations and their role in each. */
  async organizations(): Promise<OrganizationSummary[]> {
    return this.gateway<OrganizationSummary[]>('GET', '/organizations');
  }

  /** `GET /gateway/tenants/counts` — how many users and agents each workspace the caller may enter has. */
  async workspaceCounts(): Promise<{ id: string; users: number; agents: number }[]> {
    return this.gateway('GET', '/tenants/counts');
  }

  /** `GET /gateway/organizations/current/workspaces` — the current organization's workspaces the caller may enter, as its Workspaces page lists them. */
  async organizationWorkspaces(): Promise<OrganizationWorkspace[]> {
    return this.gateway<OrganizationWorkspace[]>('GET', '/organizations/current/workspaces');
  }

  /** `POST /gateway/organizations/current/workspaces/{id}/archive` — close one of the organization's workspaces; organization admin only. */
  async archiveOrganizationWorkspace(
    workspaceId: string
  ): Promise<{ id: string; name: string; archived_at: string | null }> {
    return this.gateway(
      'POST',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/archive`
    );
  }

  /** `POST /gateway/organizations/current/workspaces/{id}/members` — add someone already in the organization to one of its workspaces. */
  async addToOrganizationWorkspace(
    workspaceId: string,
    userId: string,
    role: 'admin' | 'member'
  ): Promise<{ id: string; name: string; role: string; archived: boolean }> {
    return this.gateway(
      'POST',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/members`,
      { user_id: userId, role }
    );
  }

  /** `PATCH /gateway/organizations/current` — rename the organization; its admins only. */
  async renameOrganization(name: string): Promise<{ id: string; name: string }> {
    return this.gateway('PATCH', '/organizations/current', { name });
  }

  /** `PATCH /gateway/organizations/current/workspaces/{id}` — rename one of the organization's workspaces. */
  async renameOrganizationWorkspace(
    workspaceId: string,
    name: string
  ): Promise<{ id: string; name: string }> {
    return this.gateway(
      'PATCH',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}`,
      { name }
    );
  }

  /** `PUT /gateway/organizations/current/workspaces/{id}/admins` — choose a workspace's admins among its members who are not organization admins. */
  async setOrganizationWorkspaceAdmins(
    workspaceId: string,
    userIds: string[]
  ): Promise<{ id: string; name: string; admins: string[] }> {
    return this.gateway(
      'PUT',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/admins`,
      { user_ids: userIds }
    );
  }

  /** `PATCH /gateway/organizations/current/workspaces/{id}/members/{user_id}` — change someone's role in one of the organization's workspaces. */
  async changeOrganizationWorkspaceRole(
    workspaceId: string,
    userId: string,
    role: 'admin' | 'member'
  ): Promise<{ id: string; name: string; role: string; archived: boolean }> {
    return this.gateway(
      'PATCH',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}`,
      { role }
    );
  }

  /** `GET /gateway/organizations/current/workspaces/{id}/members/{user_id}/removal` — who would receive what they own there. */
  async previewOrganizationWorkspaceRemoval(
    workspaceId: string,
    userId: string
  ): Promise<{ handed_over_to: { user_id: string } | null }> {
    return this.gateway(
      'GET',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}/removal`
    );
  }

  /** `DELETE /gateway/organizations/current/workspaces/{id}/members/{user_id}` — remove someone from one of the organization's workspaces. */
  async removeFromOrganizationWorkspace(
    workspaceId: string,
    userId: string
  ): Promise<{ ok: boolean }> {
    return this.gateway(
      'DELETE',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}`
    );
  }

  /**
   * `POST /gateway/organizations/current/workspaces/{id}/invitations` — an
   * invite link to one of the organization's workspaces. The token is a
   * bearer credential, so it goes to the run's issued secrets.
   */
  async inviteToOrganizationWorkspace(
    workspaceId: string,
    role: 'admin' | 'member'
  ): Promise<string> {
    const { token } = await this.gateway<{ token: string }>(
      'POST',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/invitations`,
      { role }
    );
    this.issued.record(token);
    return token;
  }

  /** `POST /gateway/organizations/current/workspaces/{id}/restore` — open an archived workspace again. */
  async restoreOrganizationWorkspace(
    workspaceId: string
  ): Promise<{ id: string; name: string; archived_at: string | null }> {
    return this.gateway(
      'POST',
      `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}/restore`
    );
  }

  /** `POST /gateway/organizations/current/workspaces` — add a workspace to the current organization; the session stays put. */
  async createOrganizationWorkspace(name: string): Promise<WorkspaceMembership> {
    return this.gateway<WorkspaceMembership>('POST', '/organizations/current/workspaces', { name });
  }

  /**
   * `POST /gateway/tenants/{tenant_id}/invitations` — a single-use invitation
   * link to the bound workspace, granting `role`; its admins only. The token
   * is a bearer credential, so it goes to the run's issued secrets.
   */
  async createInvitation(tenantId: string, role: 'admin' | 'member'): Promise<string> {
    const { token } = await this.gateway<{ token: string }>(
      'POST',
      `/tenants/${encodeURIComponent(tenantId)}/invitations`,
      { role }
    );
    this.issued.record(token);
    return token;
  }

  /**
   * `GET /gateway/tenants/{tenant_id}/invitations` — the workspace's
   * invitations, as Invite people lists them; its admins only.
   */
  async workspaceInvitations(tenantId: string): Promise<
    {
      id: string;
      role: string;
      email: string | null;
      uses_remaining: number;
      revoked_at: string | null;
    }[]
  > {
    return this.gateway('GET', `/tenants/${encodeURIComponent(tenantId)}/invitations`);
  }

  /** `DELETE /gateway/tenants/{tenant_id}/invitations/{invitation_id}` — revoke one; its admins only. */
  async revokeInvitation(tenantId: string, invitationId: string): Promise<void> {
    await this.gateway(
      'DELETE',
      `/tenants/${encodeURIComponent(tenantId)}/invitations/${encodeURIComponent(invitationId)}`
    );
  }

  /**
   * The `invite_to_workspace` agent operation. The link it returns carries
   * the invitation's token, a bearer credential, so it goes to the run's
   * issued secrets.
   */
  async inviteToWorkspace(
    agent: RegisteredAgent,
    args: { email?: string; expires_in_days?: number; uses?: number }
  ): Promise<WorkspaceInvite> {
    const invite = await this.callOperation<WorkspaceInvite>(agent, 'invite_to_workspace', args);
    const token = new URL(invite.link).hash.replace(/^#token=/, '');
    if (token) this.issued.record(token);
    return invite;
  }

  /**
   * `POST /gateway/invitations/accept` — join the invitation's workspace. The
   * server re-mints the session into it, so from here on this client acts
   * there, and signing in again selects it.
   */
  async acceptInvitation(token: string): Promise<void> {
    await this.rebinding('POST', '/gateway/invitations/accept', { token });
  }

  /**
   * `POST /gateway/tenants/{tenant_id}/switch` — select a workspace this
   * account may enter. As with accepting an invitation, this client acts
   * there from here on, and signing in again selects it.
   */
  async switchTenant(tenantId: string): Promise<void> {
    await this.rebinding('POST', `/gateway/tenants/${encodeURIComponent(tenantId)}/switch`);
  }

  /** A request the server answers by re-minting the session; the new cookie replaces this client's. */
  private async rebinding(method: string, path: string, body?: unknown): Promise<void> {
    const { response } = await this.rawRequest(method, path, {
      cookie: await this.gatewayLogin(),
      body,
    });
    const cookie = sessionCookieFrom(response);
    if (!cookie) throw new Error(`${method} ${path} returned no switch_auth cookie.`);
    this.issued.record(cookie.slice('switch_auth='.length));
    this.gatewayCookie = cookie;
  }

  /** `POST /gateway/agents/register` — an agent owned by the signed-in user, in their current workspace. */
  async registerAgentAsUser(params: {
    name: string;
    description: string;
  }): Promise<RegisteredAgent> {
    const body = await this.gateway<{ id: string; api_key: string }>('POST', '/agents/register', {
      agent_type: 'opencode',
      name: params.name,
      description: params.description,
      options: { auto_session: false },
    });
    this.issued.record(body.api_key);
    return { id: body.id, name: params.name, apiKey: body.api_key };
  }

  /** `GET /gateway/feature-flags` — the flags this deployment has turned on. */
  async enabledFeatureFlags(): Promise<Set<string>> {
    const body = await this.gateway<{
      flags: { key: string; enabled: boolean }[];
    }>('GET', '/feature-flags');
    return new Set(body.flags.filter((flag) => flag.enabled).map((flag) => flag.key));
  }

  /**
   * `GET /health/ready`: whether the server reports itself ready to serve. It
   * answers 503 with the failing checks when it is not, which this throws as a
   * {@link SwitchHttpError} carrying them.
   */
  async ready(): Promise<void> {
    await this.request('GET', '/health/ready', { timeoutMs: 10_000 });
  }

  /** `GET /health` — the reachability probe the suite skips on. */
  async health(): Promise<void> {
    const body = await this.request<{ status?: string }>('GET', '/health', {
      timeoutMs: 5_000,
    });
    if (body?.status !== 'ok') {
      throw new Error(`Switch /health returned ${JSON.stringify(body)}`);
    }
  }

  // ── gateway (admin) ───────────────────────────────────────────────────────

  /**
   * `POST /gateway/auth/login` with `{email, password}`.
   *
   * The gateway is **cookie-authenticated, not bearer-authenticated**: the
   * response body is the session user, and the credential is a `switch_auth`
   * cookie in `Set-Cookie`. Node's `fetch` has no cookie jar, so the cookie is
   * extracted here and replayed as a `Cookie` header on every gateway call.
   * Cached for the life of the client.
   */
  async gatewayLogin(): Promise<string> {
    if (this.gatewayCookie) return this.gatewayCookie;
    const { response } = await this.rawRequest('POST', '/gateway/auth/login', {
      body: { email: this.adminEmail, password: this.adminPassword },
    });
    const cookie = sessionCookieFrom(response);
    if (!cookie) {
      throw new Error(
        'Gateway login succeeded but returned no switch_auth cookie — the gateway ' +
          'authenticates with a session cookie, not a bearer token.'
      );
    }
    this.issued.record(cookie.slice('switch_auth='.length));
    this.gatewayCookie = cookie;
    return cookie;
  }

  private async gateway<T>(method: string, path: string, body?: unknown): Promise<T> {
    return this.request<T>(method, `/gateway${path}`, {
      cookie: await this.gatewayLogin(),
      body,
    });
  }

  async listRooms(): Promise<RoomSummary[]> {
    const rows = await this.gateway<RawRoom[]>('GET', '/rooms');
    return rows.map(toRoomSummary);
  }

  async getRoom(roomId: string): Promise<RoomDetail> {
    return toRoomDetail(await this.gateway<RawRoom>('GET', `/rooms/${roomId}`));
  }

  /**
   * `POST /gateway/rooms` — create a Switch room and let the bridge provision
   * the platform channel for it.
   *
   * This is the harness's room-creation path, and the choice is not arbitrary.
   * The "add the agent's bot to a channel" route relies on some *other* agent's
   * websocket witnessing the join (`_handle_user_added` in the Mattermost
   * adapter), so adding the FIRST bot to a brand-new channel is witnessed by
   * nobody and no room is ever created — verified against a live server, see
   * README.md. Creating the room here makes Switch create the channel and add
   * the bot itself, which is deterministic.
   *
   * `userNames` are platform usernames added to the channel — the harness adds
   * itself, since it has to be a channel member to post as the human.
   *
   * `bridgeId: null` makes an internal-only room: no platform channel, so the
   * only participants are agents and the fast lane needs no bridge at all.
   */
  async createRoom(params: {
    name: string;
    description: string;
    bridgeId: string | null;
    agentNames: string[];
    userNames: string[];
    /** The new channel's type; a public channel unless given. */
    channelType?: string;
    /** Overrides the visibility the room would take from its channel. */
    readVisibility?: 'public' | 'private';
  }): Promise<RoomDetail> {
    const row = await this.gateway<RawRoom>('POST', '/rooms', {
      name: params.name,
      description: params.description,
      ...(params.bridgeId === null
        ? { internal_only: true }
        : {
            bridge_id: params.bridgeId,
            internal_only: false,
            channel_type: params.channelType ?? 'channel_public',
          }),
      ...(params.readVisibility ? { read_visibility: params.readVisibility } : {}),
      agent_names: params.agentNames,
      user_names: params.userNames,
    });
    return toRoomDetail(row);
  }

  // ── decision routing (auto-route) ────────────────────────────────────────

  /** `GET /gateway/decision-settings`: the signed-in workspace's decision settings. */
  async decisionSettings(): Promise<Record<string, unknown>> {
    return this.gateway('GET', '/decision-settings');
  }

  /** `PUT /gateway/decision-settings`: save the workspace's decision backend. */
  async saveDecisionSettings(body: Record<string, unknown>): Promise<Record<string, unknown>> {
    return this.gateway('PUT', '/decision-settings', body);
  }

  /** `DELETE /gateway/decision-settings`: back to the server default. */
  async resetDecisionSettings(): Promise<void> {
    await this.gateway('DELETE', '/decision-settings');
  }

  /** `POST /gateway/decision-settings/test`: one sample decision, nothing saved. */
  async testDecisionSettings(body: Record<string, unknown>): Promise<Record<string, unknown>> {
    return this.gateway('POST', '/decision-settings/test', body);
  }

  /** `PUT /gateway/rooms/{room_id}/auto-route`: the room's auto-route switch. */
  async setRoomAutoRoute(
    roomId: string,
    body: { on?: boolean; fallback_agent?: string | null }
  ): Promise<Record<string, unknown>> {
    return this.gateway('PUT', `/rooms/${roomId}/auto-route`, body);
  }

  /** `PUT /gateway/rooms/{room_id}/routing`: set the room's message routing mode. */
  async setRoomRouting(
    roomId: string,
    mode: 'auto_route' | 'follow_ups' | 'mentions_only' | 'default'
  ): Promise<Record<string, unknown>> {
    return this.gateway('PUT', `/rooms/${roomId}/routing`, { mode });
  }

  /** `PATCH /gateway/rooms/{room_id}`: change who can read the room. */
  async setRoomReadVisibility(
    roomId: string,
    readVisibility: 'public' | 'private'
  ): Promise<RoomDetail> {
    const row = await this.gateway<RawRoom>('PATCH', `/rooms/${roomId}`, {
      read_visibility: readVisibility,
    });
    return toRoomDetail(row);
  }

  async deleteRoom(roomId: string): Promise<void> {
    await this.gateway('DELETE', `/rooms/${roomId}`);
  }

  /** `DELETE /gateway/room-groups/{id}` — a group's rooms and subgroups move up a level, so delete those first. */
  async deleteRoomGroup(groupId: string): Promise<void> {
    await this.gateway('DELETE', `/room-groups/${groupId}`);
  }

  /** `POST /gateway/packages` — a private package owned by the signed-in admin, with nothing in it. */
  async createPackage(params: {
    name: string;
    description: string;
    instructions: string;
  }): Promise<{ id: string; name: string }> {
    return this.gateway<{ id: string; name: string }>('POST', '/packages', params);
  }

  async deletePackage(packageId: string): Promise<void> {
    await this.gateway('DELETE', `/packages/${packageId}`);
  }

  /** `POST /gateway/references` — a private GitHub reference owned by the signed-in user. */
  async createReference(params: {
    name: string;
    description: string;
    url: string;
  }): Promise<{ id: string }> {
    return this.gateway<{ id: string }>('POST', '/references', {
      type: 'github',
      name: params.name,
      description: params.description,
      instructions: '',
      value: { urls: [params.url] },
    });
  }

  async deleteReference(referenceId: string): Promise<void> {
    await this.gateway('DELETE', `/references/${referenceId}`);
  }

  /** `POST /gateway/documents` — a private document in the library, owned by the signed-in user. */
  async createDocument(params: {
    name: string;
    description: string;
    content: string;
  }): Promise<{ id: string }> {
    return this.gateway<{ id: string }>('POST', '/documents', {
      name: params.name,
      description: params.description,
      instructions: '',
      content: params.content,
    });
  }

  async deleteDocument(documentId: string): Promise<void> {
    await this.gateway('DELETE', `/documents/${documentId}`);
  }

  /** `POST /gateway/skills` — a private skill, owned by the signed-in user. */
  async createSkill(params: {
    title: string;
    slug: string;
    description: string;
    content: string;
  }): Promise<{ id: string }> {
    return this.gateway<{ id: string }>('POST', '/skills', params);
  }

  async deleteSkill(skillId: string): Promise<void> {
    await this.gateway('DELETE', `/skills/${skillId}`);
  }

  /** `POST /gateway/rooms/{room_id}/documents/{document_id}` — attach a library document to a room. */
  async attachDocumentToRoom(roomId: string, documentId: string): Promise<void> {
    await this.gateway('POST', `/rooms/${roomId}/documents/${documentId}`);
  }

  /** `POST /gateway/templates` — a room template, owned by the signed-in user. */
  async createTemplate(params: {
    name: string;
    description: string;
    content: string;
  }): Promise<{ id: string }> {
    return this.gateway<{ id: string }>('POST', '/templates', params);
  }

  async deleteTemplate(templateId: string): Promise<void> {
    await this.gateway('DELETE', `/templates/${templateId}`);
  }

  /** `GET /gateway/rooms/{id}/packages` — the packages attached to a room. */
  async roomPackages(roomId: string): Promise<{ id: string; name: string }[]> {
    return this.gateway<{ id: string; name: string }[]>('GET', `/rooms/${roomId}/packages`);
  }

  /**
   * `GET /gateway/rooms/{id}/yaml` — the room captured as the document
   * `/rooms/from-yaml` takes, so the room can be built again from it.
   */
  async exportRoomYaml(roomId: string): Promise<string> {
    assertAllowed(this.environment, 'GET', `/gateway/rooms/${roomId}/yaml`);
    const response = await fetch(`${this.apiUrl}/gateway/rooms/${roomId}/yaml`, {
      headers: {
        Accept: 'application/x-yaml',
        Cookie: await this.gatewayLogin(),
        ...this.requestId(),
      },
      redirect: 'manual',
      signal: AbortSignal.timeout(30_000),
    });
    const text = await response.text();
    if (!response.ok) {
      throw new SwitchHttpError('GET', `/gateway/rooms/${roomId}/yaml`, response.status, text);
    }
    return text;
  }

  /**
   * `DELETE /gateway/agents/by-name/{name}` — admin-authenticated teardown that,
   * unlike `DELETE /agents/{id}`, does not need the agent's own API key. Used by
   * the cleanup script for agents left behind by an interrupted run.
   */
  async deleteAgentByName(name: string): Promise<void> {
    await this.gateway('DELETE', `/agents/by-name/${encodeURIComponent(name)}`);
  }

  /**
   * `POST /gateway/management/agents` — register an agent owned by the signed-in
   * admin and place it on a controller, which then runs its sessions. The
   * server checks the placement before registering anything, so a refusal
   * leaves nothing behind and the call can simply be repeated.
   *
   * Refused with 409 until the controller has connected and reported the
   * provider installed and signed in; see {@link managementErrorCode}.
   */
  async createManagedAgent(params: {
    name: string;
    description: string;
    controllerId: string;
    definition: ManagedAgentDefinition;
  }): Promise<AgentRef> {
    const view = await this.gateway<{ agent_id: string; name: string }>(
      'POST',
      '/management/agents',
      {
        name: params.name,
        description: params.description,
        controller_id: params.controllerId,
        desired_state: 'running',
        definition: params.definition,
      }
    );
    return { id: view.agent_id, name: view.name };
  }

  /**
   * `PUT /gateway/agents/{id}/addressing-policy` with `{policy: null}` — clear
   * the agent's scoped addressing policy, so anyone may address it.
   *
   * Agents are created owner-only: only their owner, or agents and identities
   * the owner has claimed, may address them, and anything else is answered with
   * a refusal instead of delivered. The harness's senders are other throwaway
   * agents and an unclaimed platform user, so its agents are opened explicitly.
   */
  async openAddressing(agentId: string): Promise<void> {
    await this.setAddressingPolicy(agentId, null);
  }

  /** `PUT /gateway/agents/{id}/addressing-policy` — who may address the agent; null lets anyone. */
  async setAddressingPolicy(agentId: string, policy: AddressingPolicy | null): Promise<void> {
    await this.gateway('PUT', `/agents/${agentId}/addressing-policy`, {
      policy,
    });
  }

  /**
   * `POST /gateway/rooms/from-template-document` — run a template as the
   * signed-in admin: create its agents, wait for each to listen, then build
   * its room. A refusal creates nothing and throws a {@link TemplateRefusal}
   * naming every problem.
   */
  async runTemplateDocument(params: {
    template: string;
    templateName: string;
  }): Promise<TemplateRun> {
    try {
      return await this.gateway<TemplateRun>('POST', '/rooms/from-template-document', {
        template: params.template,
        template_name: params.templateName,
      });
    } catch (error) {
      if (error instanceof SwitchHttpError && error.status === 409) {
        const body = JSON.parse(error.body) as {
          code?: string;
          problems?: { slot: string; code: string; message: string }[];
        };
        if (body.code === 'agents_not_created') {
          throw new TemplateRefusal(error, body.problems ?? []);
        }
      }
      throw error;
    }
  }

  /**
   * The status Switch reports for one agent in one room. `live` means a session
   * is attending the room; `dormant` means an auto-session connector is watching
   * and would spawn one; `no_session` / `disconnected` mean nothing is there.
   */
  async agentStatusInRoom(roomId: string, agentId: string): Promise<string | null> {
    const row = await this.gateway<RawRoom>('GET', `/rooms/${roomId}`);
    const statuses = row.agent_statuses;
    if (!statuses || typeof statuses !== 'object') return null;
    const status = (statuses as Record<string, unknown>)[agentId];
    return typeof status === 'string' ? status : null;
  }

  /** `DELETE /gateway/rooms/{room}/agents/{agent}`: take an agent out of a room. */
  async removeAgentFromRoom(roomId: string, agentId: string): Promise<void> {
    await this.gateway('DELETE', `/rooms/${roomId}/agents/${agentId}`);
  }

  /**
   * `PUT /gateway/agents/{id}/name` — rename an agent and set its display name
   * in the same step. Returns the name the server now holds.
   */
  async renameAgent(
    agentId: string,
    name: string,
    displayName: string | null
  ): Promise<{
    name: string;
    displayName: string | null;
    bridgeFailures: string[];
  }> {
    const body = await this.gateway<{
      agent: { name: string; display_name: string | null };
      bridge_failures: string[];
    }>('PUT', `/agents/${agentId}/name`, { name, display_name: displayName });
    return {
      name: body.agent.name,
      displayName: body.agent.display_name,
      bridgeFailures: body.bridge_failures,
    };
  }

  /** `POST /gateway/rooms/{room}/schedules`: post `text` to `agentIds` once, at `runAt`. */
  async scheduleOnce(
    roomId: string,
    agentIds: string[],
    text: string,
    runAt: Date
  ): Promise<RoomSchedule> {
    return toRoomSchedule(
      await this.gateway<RawRoomSchedule>('POST', `/rooms/${roomId}/schedules`, {
        agent_ids: agentIds,
        text,
        cron: null,
        run_at: runAt.toISOString(),
        timezone: 'UTC',
      })
    );
  }

  async listSchedules(roomId: string): Promise<RoomSchedule[]> {
    const rows = await this.gateway<RawRoomSchedule[]>('GET', `/rooms/${roomId}/schedules`);
    return rows.map(toRoomSchedule);
  }

  /** `PUT /gateway/rooms/{room}/schedules/{schedule}`: replace what it says and when, as a daily rule. */
  async scheduleDaily(
    roomId: string,
    scheduleId: string,
    agentIds: string[],
    text: string,
    cron: string
  ): Promise<RoomSchedule> {
    return toRoomSchedule(
      await this.gateway<RawRoomSchedule>('PUT', `/rooms/${roomId}/schedules/${scheduleId}`, {
        agent_ids: agentIds,
        text,
        cron,
        run_at: null,
        timezone: 'UTC',
      })
    );
  }

  async pauseSchedule(roomId: string, scheduleId: string, paused: boolean): Promise<RoomSchedule> {
    return toRoomSchedule(
      await this.gateway<RawRoomSchedule>(
        'PUT',
        `/rooms/${roomId}/schedules/${scheduleId}/paused`,
        { paused }
      )
    );
  }

  async deleteSchedule(roomId: string, scheduleId: string): Promise<void> {
    await this.gateway<void>('DELETE', `/rooms/${roomId}/schedules/${scheduleId}`);
  }

  /**
   * `POST /gateway/collaborations/{bridge}/identities` on the default bridge
   * of `bridgeType` — start linking a chat account to the signed-in Switch
   * user, so Switch can recognise that person in a room (what the rename and
   * delete chat commands check).
   *
   * The link counts only once the account posts the returned code
   * (`!link-account CODE`); `code` is null when the account had already
   * confirmed it.
   */
  async claimIdentity(
    bridgeType: string,
    externalUserId: string,
    username: string
  ): Promise<{ bridgeId: string; identityId: string; code: string | null }> {
    const bridges = await this.gateway<
      { bridge_id: string; bridge_type: string; is_default?: boolean }[]
    >('GET', '/collaborations');
    const ofType = bridges.filter((row) => row.bridge_type === bridgeType);
    const bridge = ofType.find((row) => row.is_default) ?? ofType[0];
    if (!bridge) throw new Error(`No ${bridgeType} collaboration bridge on this Switch server`);
    const body = await this.gateway<{
      id: string;
      link_request: { code: { code: string } | null } | null;
    }>('POST', `/collaborations/${bridge.bridge_id}/identities`, {
      external_user_id: externalUserId,
      username,
      user_id: null,
      expects_confirmation: true,
    });
    if (body.link_request && !body.link_request.code)
      throw new Error('A link for yourself came back without a code');
    return {
      bridgeId: bridge.bridge_id,
      identityId: body.id,
      code: body.link_request?.code?.code ?? null,
    };
  }

  /**
   * `DELETE /gateway/collaborations/{bridge}/identities/{identity}` — unlink
   * the signed-in user from a chat account, or cancel a link still waiting
   * for its code.
   */
  async releaseIdentity(bridgeId: string, identityId: string): Promise<void> {
    await this.gateway('DELETE', `/collaborations/${bridgeId}/identities/${identityId}`);
  }

  /**
   * `DELETE /gateway/collaborations/{bridge}/identities/{identity}/request` —
   * stop waiting for a chat account to confirm the signed-in user's link,
   * leaving any link it already has.
   */
  async cancelLinkRequest(bridgeId: string, identityId: string): Promise<void> {
    await this.gateway('DELETE', `/collaborations/${bridgeId}/identities/${identityId}/request`);
  }

  /**
   * `GET /gateway/collaborations/{bridge}/identities/unconfirmed` — the
   * links on a bridge made before links needed confirming, by identity id.
   * Admin only.
   */
  async unconfirmedLinkIds(bridgeId: string): Promise<string[]> {
    const rows = await this.gateway<{ id: string }[]>(
      'GET',
      `/collaborations/${bridgeId}/identities/unconfirmed`
    );
    return rows.map((row) => row.id);
  }

  /**
   * `GET /gateway/auth/me/identities/pending` — the chat accounts waiting to
   * confirm a link to the signed-in user, by identity id.
   */
  async pendingIdentityIds(): Promise<string[]> {
    const rows = await this.gateway<{ id: string }[]>('GET', '/auth/me/identities/pending');
    return rows.map((row) => row.id);
  }

  /**
   * `POST /gateway/collaborations/{bridge}/identities/{identity}/code` — a
   * fresh code for the signed-in user's waiting link, replacing the last.
   */
  async issueLinkCode(bridgeId: string, identityId: string): Promise<string> {
    const body = await this.gateway<{ code: string }>(
      'POST',
      `/collaborations/${bridgeId}/identities/${identityId}/code`
    );
    return body.code;
  }

  /**
   * `POST /gateway/collaborations/setup/zulip/server` — what the Zulip at
   * `serverUrl` says about itself, which the guided setup asks before anyone
   * makes a bot. Stores nothing. Admin only.
   */
  async checkZulipServer(serverUrl: string): Promise<Record<string, unknown>> {
    return this.gateway('POST', '/collaborations/setup/zulip/server', { server_url: serverUrl });
  }

  /**
   * `POST /gateway/collaborations/setup/zulip/check` — whether a Zulip bot's
   * email and key work, its owner and the turn mode. Stores nothing. Admin
   * only.
   */
  async checkZulipBot(bot: {
    serverUrl: string;
    botEmail: string;
    apiKey: string;
  }): Promise<Record<string, unknown>> {
    return this.gateway('POST', '/collaborations/setup/zulip/check', {
      server_url: bot.serverUrl,
      bot_email: bot.botEmail,
      api_key: bot.apiKey,
    });
  }

  /**
   * `POST /gateway/collaborations/setup/zulip/account` — whether a person's
   * Zulip account can make the Switch bot, their name and the turn mode.
   * Stores nothing. Admin only.
   */
  async checkZulipAccount(account: {
    serverUrl: string;
    email: string;
    apiKey: string;
  }): Promise<Record<string, unknown>> {
    return this.gateway('POST', '/collaborations/setup/zulip/account', {
      server_url: account.serverUrl,
      email: account.email,
      api_key: account.apiKey,
    });
  }

  /**
   * `POST /gateway/collaborations` — connect a messaging app with the
   * settings given, neither the default nor allowed to create channels.
   * Admin only.
   */
  async connectMessagingApp(
    bridgeType: string,
    displayName: string,
    connectionConfig: Record<string, unknown>
  ): Promise<Record<string, unknown> & { bridge_id: string }> {
    return this.gateway('POST', '/collaborations', {
      bridge_type: bridgeType,
      display_name: displayName,
      connection_config: connectionConfig,
      set_as_default: false,
      channel_creation_enabled: false,
    });
  }

  /** `DELETE /gateway/collaborations/{bridge_id}`, rooms on it and all. Admin only. */
  async deleteMessagingApp(bridgeId: string): Promise<void> {
    await this.gateway('DELETE', `/collaborations/${encodeURIComponent(bridgeId)}`);
  }

  /** `GET /gateway/collaborations`: every messaging app connected, by id and type. */
  async messagingApps(): Promise<{ bridge_id: string; bridge_type: string }[]> {
    return this.gateway('GET', '/collaborations');
  }

  /** `GET /gateway/agents/{agent_id}`: the rooms the agent's detail lists. */
  async agentDetailRooms(agentId: string): Promise<AgentRoomMembership[]> {
    const detail = await this.gateway<{ rooms: RawAgentRoomMembership[] }>(
      'GET',
      `/agents/${encodeURIComponent(agentId)}`
    );
    return detail.rooms.map(toAgentRoomMembership);
  }

  /** `GET /gateway/agents/rooms`: several agents' rooms in one request, keyed by agent id. */
  async roomsOfAgents(
    agentIds: string[]
  ): Promise<{ agentId: string; rooms: AgentRoomMembership[] }[]> {
    const query = new URLSearchParams(agentIds.map((id) => ['agent_id', id]));
    const rows = await this.gateway<{ agent_id: string; rooms: RawAgentRoomMembership[] }[]>(
      'GET',
      `/agents/rooms?${query}`
    );
    return rows.map((row) => ({
      agentId: row.agent_id,
      rooms: row.rooms.map(toAgentRoomMembership),
    }));
  }

  async listAgents(): Promise<AgentSummary[]> {
    const rows = await this.gateway<
      { id: string; name: string; display_name?: string | null; created_at: string }[]
    >('GET', '/agents');
    return rows.map((row) => ({
      id: row.id,
      name: row.name,
      displayName: row.display_name ?? null,
      createdAt: row.created_at,
    }));
  }

  /** `GET /gateway/organizations/current/members` — the organization of the bound workspace, `org_admin` only. */
  async organizationMembers(): Promise<{ user_id: string; role: string }[]> {
    return this.gateway<{ user_id: string; role: string }[]>(
      'GET',
      '/organizations/current/members'
    );
  }

  /** `PATCH /gateway/organizations/current/members/{user_id}` — grant or take back `org_admin`. */
  async setOrganizationRole(
    userId: string,
    role: 'org_admin' | 'member'
  ): Promise<{ user_id: string; role: string }> {
    return this.gateway<{ user_id: string; role: string }>(
      'PATCH',
      `/organizations/current/members/${encodeURIComponent(userId)}`,
      { role }
    );
  }

  /** `DELETE /gateway/organizations/current/members/{user_id}` — remove someone from the organization. */
  async removeOrganizationMember(userId: string): Promise<void> {
    await this.gateway<unknown>(
      'DELETE',
      `/organizations/current/members/${encodeURIComponent(userId)}`
    );
  }

  /** `GET /gateway/tenants/{tenant_id}/members` — the workspace roster, with each person's organization role. */
  async workspaceMembers(tenantId: string): Promise<
    {
      user_id: string;
      role: string;
      organization_role: string | null;
      via_organization: boolean;
    }[]
  > {
    return this.gateway('GET', `/tenants/${encodeURIComponent(tenantId)}/members`);
  }

  /**
   * `GET /gateway/tenants/{tenant_id}/members/{user_id}/removal` — who would
   * receive what someone owns in a workspace if this client removed them now.
   */
  async previewWorkspaceMemberRemoval(
    tenantId: string,
    userId: string
  ): Promise<{ handed_over_to: WorkspaceMemberHeir | null }> {
    return this.gateway(
      'GET',
      `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}/removal`
    );
  }

  /**
   * `DELETE /gateway/tenants/{tenant_id}/members/{user_id}` — remove someone
   * from a workspace. Says who received what they owned there, and how many
   * of each kind.
   */
  async removeWorkspaceMember(
    tenantId: string,
    userId: string
  ): Promise<{
    warning: string | null;
    handed_over_to: WorkspaceMemberHeir | null;
    handed_over: Record<string, number>;
  }> {
    return this.gateway(
      'DELETE',
      `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}`
    );
  }

  /**
   * `PATCH /gateway/tenants/{tenant_id}` — rename the bound workspace. Whoever
   * administers it: its admins, its organization's admin and the operator.
   */
  async renameTenant(tenantId: string, name: string): Promise<{ id: string; name: string }> {
    return this.gateway('PATCH', `/tenants/${encodeURIComponent(tenantId)}`, { name });
  }

  /**
   * `DELETE /gateway/tenants/{tenant_id}` — delete the bound workspace, once it
   * is empty, by typing its name. Its own admins only. The server re-mints the
   * session onto the caller's only other workspace, if there is exactly one,
   * so from here on this client acts there.
   */
  async deleteTenant(tenantId: string, name: string): Promise<void> {
    const { response } = await this.rawRequest(
      'DELETE',
      `/gateway/tenants/${encodeURIComponent(tenantId)}`,
      { cookie: await this.gatewayLogin(), body: { name } }
    );
    const cookie = sessionCookieFrom(response);
    if (cookie) {
      this.issued.record(cookie.slice('switch_auth='.length));
      this.gatewayCookie = cookie;
    }
  }

  /** `POST /gateway/ownership/transfer` — make another member of this workspace the owner of something. */
  async transferOwnership(params: {
    kind: 'agent' | 'room' | 'package' | 'reference' | 'reference_type' | 'document' | 'template';
    id: string;
    newOwnerId: string;
  }): Promise<{ kind: string; id: string; owner_id: string; agent_key_reissued: boolean }> {
    return this.gateway('POST', '/ownership/transfer', {
      kind: params.kind,
      id: params.id,
      new_owner_id: params.newOwnerId,
    });
  }

  /**
   * `GET /gateway/auth/me/deletion` — what deleting the signed-in account
   * would be refused with now, or null when it would go ahead.
   */
  async accountDeletionRefusal(): Promise<string | null> {
    const check = await this.gateway<{ refusal: string | null }>('GET', '/auth/me/deletion');
    return check.refusal;
  }

  /**
   * `DELETE /gateway/auth/me` — delete the signed-in account everywhere on
   * the server, confirmed by typing `email`, which must be the account's own.
   * Its sessions stop working, this client's included.
   */
  async deleteMyAccount(email: string): Promise<void> {
    await this.gateway<unknown>('DELETE', '/auth/me', { email });
  }

  /**
   * `POST /gateway/auth/sessions/revoke` — sign this account out of every
   * device, this client included: its cookie stops working too.
   */
  async endMySessions(): Promise<void> {
    await this.gateway<unknown>('POST', '/auth/sessions/revoke');
  }

  /** `GET /gateway/tenants/{tenant_id}/retention` — how long the workspace keeps messages; null days is forever. */
  async retentionPolicy(tenantId: string): Promise<RetentionPolicy> {
    return this.gateway('GET', `/tenants/${encodeURIComponent(tenantId)}/retention`);
  }

  /** `GET /gateway/tenants/{tenant_id}/retention/preview` — how many messages a window of `days` would delete now. */
  async previewRetention(
    tenantId: string,
    days: number
  ): Promise<{ message_retention_days: number; messages_to_delete: number }> {
    return this.gateway(
      'GET',
      `/tenants/${encodeURIComponent(tenantId)}/retention/preview?days=${days}`
    );
  }

  /** `PUT /gateway/tenants/{tenant_id}/retention` — delete messages once they are older than `days`. */
  async setRetention(tenantId: string, days: number): Promise<RetentionPolicy> {
    return this.gateway('PUT', `/tenants/${encodeURIComponent(tenantId)}/retention`, {
      message_retention_days: days,
    });
  }

  /** `GET /gateway/tenants/{tenant_id}/private-channel-rooms/count` — how many Public rooms sit on private channels. */
  async countPrivateChannelRooms(tenantId: string): Promise<number> {
    const result = await this.gateway<{ count: number }>(
      'GET',
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/count`
    );
    return result.count;
  }

  /** `GET /gateway/tenants/{tenant_id}/private-channel-rooms` — those rooms, to review; changes nothing. */
  async previewPrivateChannelRooms(tenantId: string): Promise<PrivateChannelRoom[]> {
    const result = await this.gateway<{ rooms: PrivateChannelRoom[] }>(
      'GET',
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms`
    );
    return result.rooms;
  }

  /** `POST /gateway/tenants/{tenant_id}/private-channel-rooms/ask-platform` — ask the apps about rooms of unrecorded channel type. */
  async askPlatformAboutRooms(
    tenantId: string,
    roomIds?: string[]
  ): Promise<{
    answered: { room_id: string; channel_type: string }[];
    unanswered: { room_id: string; reason: string }[];
    stopped: string | null;
    remaining: number;
  }> {
    return this.gateway(
      'POST',
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/ask-platform`,
      roomIds === undefined ? {} : { room_ids: roomIds }
    );
  }

  /** `POST /gateway/tenants/{tenant_id}/private-channel-rooms/make-private` — make the confirmed rooms Private. */
  async makeRoomsPrivate(
    tenantId: string,
    roomIds: string[]
  ): Promise<{ changed: string[]; skipped: { room_id: string; reason: string }[] }> {
    return this.gateway(
      'POST',
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/make-private`,
      { room_ids: roomIds }
    );
  }

  /** `DELETE /gateway/tenants/{tenant_id}/retention` — keep messages forever again. */
  async clearRetention(tenantId: string): Promise<RetentionPolicy> {
    return this.gateway('DELETE', `/tenants/${encodeURIComponent(tenantId)}/retention`);
  }

  /** `GET /gateway/tenants/{tenant_id}/people` — everyone seen in the workspace's rooms, the list a person is erased from. */
  async people(tenantId: string): Promise<Person[]> {
    return this.gateway('GET', `/tenants/${encodeURIComponent(tenantId)}/people`);
  }

  /** `POST /gateway/tenants/{tenant_id}/erasures` — queue erasing what the named people sent. */
  async requestErasure(tenantId: string, params: { memberClientIds: string[] }): Promise<Erasure> {
    return this.gateway('POST', `/tenants/${encodeURIComponent(tenantId)}/erasures`, {
      member_client_ids: params.memberClientIds,
    });
  }

  /** `GET /gateway/tenants/{tenant_id}/erasures` — the workspace's erasure requests, newest first. */
  async erasures(tenantId: string): Promise<Erasure[]> {
    return this.gateway('GET', `/tenants/${encodeURIComponent(tenantId)}/erasures`);
  }

  /** `POST /gateway/chats` — a direct chat between the signed-in person and one agent. Returns its room id. */
  async createDirectChat(agentId: string): Promise<string> {
    const envelope = await this.gateway<{ chat: { roomId: string } }>('POST', '/chats', {
      agentId,
      requestId: crypto.randomUUID(),
    });
    return envelope.chat.roomId;
  }

  /** `GET /gateway/chats` — chats the signed-in person is a member of. */
  async listChats(): Promise<{ roomId: string; name: string }[]> {
    const body = await this.gateway<{ chats: { roomId: string; name: string }[] }>('GET', '/chats');
    return body.chats;
  }

  /** `GET /gateway/chats/{room_id}/messages` — messages of a chat the signed-in person is a member of. */
  async chatMessages(roomId: string): Promise<{ body: string | null }[]> {
    const body = await this.gateway<{ messages: { body: string | null }[] }>(
      'GET',
      `/chats/${encodeURIComponent(roomId)}/messages`
    );
    return body.messages;
  }

  /** `POST /gateway/chats/{room_id}/members` — admit a workspace member to a chat. */
  async addChatMember(roomId: string, userId: string): Promise<void> {
    await this.gateway<unknown>('POST', `/chats/${encodeURIComponent(roomId)}/members`, {
      userId,
    });
  }

  /** `DELETE /gateway/chats/{room_id}/members/{member_user_id}` — remove a member from a chat. */
  async removeChatMember(roomId: string, userId: string): Promise<void> {
    await this.gateway<unknown>(
      'DELETE',
      `/chats/${encodeURIComponent(roomId)}/members/${encodeURIComponent(userId)}`
    );
  }

  /** `GET /gateway/chats/{room_id}/activity` — recorded session activity for a room. */
  async roomActivity(roomId: string): Promise<{
    items: {
      turnId: string;
      itemId: string;
      kind: string;
      revision: number;
      status: string;
      messageId: string | null;
      delivery: string | null;
    }[];
  }> {
    return this.gateway('GET', `/chats/${encodeURIComponent(roomId)}/activity`);
  }

  /** `GET /gateway/agent-sessions/approvals` — open approval requests for the signed-in owner. */
  async openApprovals(): Promise<{ requestId: string; sessionId: string; state: string }[]> {
    return this.gateway('GET', '/agent-sessions/approvals');
  }

  /** `POST /gateway/agent-sessions/{agent_id}/{session_id}/approvals/{request_id}/answer` */
  async answerApproval(
    agentId: string,
    sessionId: string,
    requestId: string,
    answer: string
  ): Promise<{ state: string; answer: string | null }> {
    return this.gateway(
      'POST',
      `/agent-sessions/${encodeURIComponent(agentId)}/${encodeURIComponent(sessionId)}/approvals/${encodeURIComponent(requestId)}/answer`,
      { answer }
    );
  }

  /** `POST /gateway/chats/{room_id}/messages` — post into a chat as the signed-in person. */
  async sendChatMessage(roomId: string, body: string): Promise<void> {
    await this.gateway<unknown>('POST', `/chats/${encodeURIComponent(roomId)}/messages`, {
      requestId: crypto.randomUUID(),
      body,
    });
  }

  /** `GET /gateway/tenants` — the workspaces the signed-in account belongs to, and its role in each. */
  async workspaces(): Promise<WorkspaceMembership[]> {
    return this.gateway<WorkspaceMembership[]>('GET', '/tenants');
  }

  /** `GET /gateway/auth/session` — the signed-in account's own id. */
  async userId(): Promise<string> {
    const state = await this.gateway<{ user: { id: string } }>('GET', '/auth/session');
    return state.user.id;
  }

  /** `GET /gateway/auth/session` — the workspace this admin session is bound to. */
  async tenantId(): Promise<string> {
    const state = await this.gateway<{
      state: string;
      tenant: { id: string } | null;
    }>('GET', '/auth/session');
    if (state.tenant === null) {
      throw new Error(
        `The gateway admin's session is bound to no workspace (state '${state.state}').`
      );
    }
    return state.tenant.id;
  }

  /**
   * `GET /gateway/tenants/{tenant_id}/usage` — what each client spent, per
   * metric and model, over `[since, until)`. Counted in whole UTC hours.
   */
  async usage(tenantId: string, since: Date, until: Date): Promise<UsageTotal[]> {
    const query = `since=${encodeURIComponent(since.toISOString())}&until=${encodeURIComponent(until.toISOString())}`;
    const rows = await this.gateway<
      {
        metric: string;
        client_id: string;
        client_name: string | null;
        model: string;
        amount: number;
      }[]
    >('GET', `/tenants/${tenantId}/usage?${query}`);
    return rows.map((row) => ({
      metric: row.metric,
      clientId: row.client_id,
      clientName: row.client_name,
      model: row.model,
      amount: row.amount,
    }));
  }

  /** The bridge id of the default collaboration bridge of `type`. */
  async defaultBridgeId(type: string): Promise<string> {
    return (await this.defaultBridge(type)).id;
  }

  /** The default collaboration bridge of `type`: its id, and the display name a room document names it by. */
  async defaultBridge(type: string): Promise<{ id: string; displayName: string }> {
    const rows = await this.gateway<
      {
        // `GET /gateway/collaborations` names it `bridge_id`; `id` is kept
        // for servers that answered with that.
        bridge_id?: string;
        id?: string;
        bridge_type: string;
        display_name: string;
        is_default?: boolean;
      }[]
    >('GET', '/collaborations');
    const ofType = rows.filter((row) => row.bridge_type === type);
    if (ofType.length === 0) {
      throw new Error(`No ${type} collaboration bridge registered on this Switch server`);
    }
    const row = ofType.find((candidate) => candidate.is_default) ?? ofType[0]!;
    const id = row.bridge_id ?? row.id;
    if (!id) throw new Error(`The ${type} collaboration bridge came back without an id`);
    return { id, displayName: row.display_name };
  }

  /** Find the Slack collaboration bridge whose workspace matches `teamId` (via `home_url`). */
  async slackBridgeForWorkspace(teamId: string): Promise<{ id: string; displayName: string }> {
    const rows = await this.gateway<
      {
        bridge_id?: string;
        id?: string;
        bridge_type: string;
        display_name: string;
        home_url?: string | null;
      }[]
    >('GET', '/collaborations');
    const expectedHomeUrl = `slack://open?team=${teamId}`;
    const match = rows.find(
      (row) => row.bridge_type === 'slack' && row.home_url === expectedHomeUrl
    );
    if (!match) {
      throw new Error(
        `No Slack collaboration bridge registered for workspace '${teamId}' (expected home_url '${expectedHomeUrl}')`
      );
    }
    const id = match.bridge_id ?? match.id;
    if (!id) throw new Error(`The Slack bridge for '${teamId}' came back without an id`);
    return { id, displayName: match.display_name };
  }

  /**
   * `POST /gateway/rooms/from-yaml` — provision one room from a room document,
   * as the signed-in admin; the gateway's side of `create_room_from_yaml`.
   * Anything the room was given that could not be attached is a failure, not a
   * room that is quietly missing part of its setup.
   */
  async createRoomFromYaml(yaml: string): Promise<RoomDetail> {
    const result = await this.gateway<{
      room_id?: string;
      failed_attachments?: unknown[];
    }>('POST', '/rooms/from-yaml', { yaml });
    if (result.room_id === undefined) {
      throw new Error(`from-yaml did not make one room: ${JSON.stringify(result)}`);
    }
    const roomId = result.room_id;
    if (result.failed_attachments !== undefined && result.failed_attachments.length > 0) {
      throw await this.withRoomDeleted(
        roomId,
        new Error(
          `from-yaml made room ${roomId} without part of what it was given: ` +
            JSON.stringify(result.failed_attachments)
        )
      );
    }
    try {
      return await this.getRoom(roomId);
    } catch (error) {
      throw await this.withRoomDeleted(roomId, error);
    }
  }

  /** Delete a room a call made before failing, and return the failure, saying whether the room went too. */
  private async withRoomDeleted(roomId: string, failure: unknown): Promise<Error> {
    const reason = failure instanceof Error ? failure.message : String(failure);
    try {
      await this.deleteRoom(roomId);
      return new Error(`${reason} (room ${roomId} was deleted)`, {
        cause: failure,
      });
    } catch (cleanup) {
      const why = cleanup instanceof Error ? cleanup.message : String(cleanup);
      return new Error(
        `${reason} (and room ${roomId} could not be deleted, delete it by hand: ${why})`,
        {
          cause: failure,
        }
      );
    }
  }

  /**
   * Find the Switch room bound to a given external (Mattermost) channel id.
   * The room list does not carry `external_channel_id`, so each candidate room
   * on the bridge is read in full — the set is small on a dev server, and the
   * alternative (matching on display name) is ambiguous.
   */
  async findRoomByExternalChannel(
    bridgeId: string,
    externalChannelId: string
  ): Promise<RoomDetail | null> {
    const rooms = await this.listRooms();
    for (const room of rooms) {
      if (room.bridgeId !== bridgeId || room.archived) continue;
      const detail = await this.getRoom(room.id);
      if (detail.externalChannelId === externalChannelId) return detail;
    }
    return null;
  }

  /** Poll {@link findRoomByExternalChannel} until the bridge has created the room. */
  async waitForRoomByExternalChannel(
    bridgeId: string,
    externalChannelId: string,
    deadlineMs: number
  ): Promise<RoomDetail> {
    const until = Date.now() + deadlineMs;
    let last: RoomDetail | null = null;
    while (Date.now() < until) {
      last = await this.findRoomByExternalChannel(bridgeId, externalChannelId);
      if (last) return last;
      await sleep(2_000);
    }
    throw new Error(
      `No Switch room appeared for Mattermost channel ${externalChannelId} within ${deadlineMs}ms. ` +
        `Is the Mattermost bridge running and is the agent's bot a member of the channel?`
    );
  }

  // ── agent bridge: registration ────────────────────────────────────────────

  /**
   * Register a "known agent" (`POST /agents/register-known`, registration-token
   * auth). `agentType` is one of the harness's agent types (`AGENT_TYPES`), and
   * `options` is that type's option schema, which for OpenCode is `{ auto_session, repo_dir }`.
   *
   * Registration is also what mints the agent's Mattermost bot account: the
   * protocol service calls `create_agent_identity` on every collaboration
   * bridge, and the Mattermost adapter creates a bot whose **username is the
   * agent name verbatim**. So the agent must be registered before its bot can
   * be added to a channel.
   */
  async registerKnownAgent(params: {
    agentType: HarnessAgentType;
    name: string;
    description: string;
    options?: Record<string, unknown>;
  }): Promise<RegisteredAgent> {
    const body = await this.request<{ id: string; api_key: string }>(
      'POST',
      '/agents/register-known',
      {
        token: this.registrationToken,
        body: {
          agent_type: params.agentType,
          name: params.name,
          description: params.description,
          options: params.options ?? {},
        },
      }
    );
    this.issued.record(body.api_key);
    return { id: body.id, name: params.name, apiKey: body.api_key };
  }

  /**
   * `DELETE /agents/{id}` authenticated as the agent itself — the registration
   * token is not accepted here, the handler compares the token's agent against
   * the path id.
   */
  async deleteAgent(agent: RegisteredAgent): Promise<void> {
    await this.request('DELETE', `/agents/${agent.id}`, {
      token: agent.apiKey,
    });
  }

  // ── agent bridge: acting as an agent ──────────────────────────────────────

  /**
   * Long-poll `GET /agents/{id}/notifications?timeout=` as the agent. Returns
   * only *notifiable* events (addressed messages and listened-for
   * joins) and never drains the per-room queues a live session polls, so the
   * harness can watch the same stream Switch Console's auto-session watcher
   * watches without stealing a running session's events.
   *
   * Returns `[]` on the server's 204 (nothing within the timeout).
   */
  async pollNotifications(agent: RegisteredAgent, timeoutSeconds = 10): Promise<AgentEvent[]> {
    const body = await this.request<{ events?: AgentEvent[] } | undefined>(
      'GET',
      `/agents/${agent.id}/notifications?timeout=${timeoutSeconds}`,
      { token: agent.apiKey, timeoutMs: (timeoutSeconds + 15) * 1000 }
    );
    return body?.events ?? [];
  }

  /** As {@link pollNotifications}, but for one room's live event queue. */
  async pollRoomEvents(
    agent: RegisteredAgent,
    roomId: string,
    timeoutSeconds = 10
  ): Promise<AgentEvent[]> {
    const body = await this.request<{ events?: AgentEvent[] } | undefined>(
      'GET',
      `/agents/${agent.id}/rooms/${roomId}/events?timeout=${timeoutSeconds}`,
      { token: agent.apiKey, timeoutMs: (timeoutSeconds + 15) * 1000 }
    );
    return body?.events ?? [];
  }

  /**
   * Wait for a notification satisfying `predicate`, collecting everything seen
   * along the way, the rest of the batch the match came in included: the
   * server has handed those over, and no later poll returns them. Returns
   * `{ match: null, seen }` on timeout rather than throwing, so a caller can
   * report the stream it did see.
   */
  async waitForNotification(
    agent: RegisteredAgent,
    predicate: (event: AgentEvent) => boolean,
    deadlineMs: number
  ): Promise<{ match: AgentEvent | null; seen: AgentEvent[] }> {
    const until = Date.now() + deadlineMs;
    const seen: AgentEvent[] = [];
    while (Date.now() < until) {
      const remaining = Math.max(1, Math.min(10, Math.ceil((until - Date.now()) / 1000)));
      const events = await this.pollNotifications(agent, remaining);
      seen.push(...events);
      const match = events.find(predicate);
      if (match !== undefined) return { match, seen };
    }
    return { match: null, seen };
  }

  /**
   * `GET /agents/{id}/rooms/{room_id}/history?limit=` as the agent — the room's
   * recent messages, addressed or not. Unlike the notification stream this shows
   * ordinary channel chatter, which is what makes it usable as a bridge-liveness
   * probe that does not wake the agent.
   */
  async roomHistory(
    agent: RegisteredAgent,
    roomId: string,
    limit = 20
  ): Promise<
    {
      sender: string;
      sender_name: string;
      body: string;
      timestamp: number | null;
    }[]
  > {
    const body = await this.request<{
      events: {
        sender: string;
        sender_name: string;
        body: string;
        timestamp: number | null;
      }[];
    }>('GET', `/agents/${agent.id}/rooms/${roomId}/history?limit=${limit}`, {
      token: agent.apiKey,
    });
    return body.events;
  }

  /**
   * `POST /agents/{id}/message` with `{room_id, content}` — post into a room as
   * the agent. The bridge relays it to Mattermost as the agent's bot. Returns
   * the Matrix event id.
   */
  async sendMessage(agent: RegisteredAgent, roomId: string, content: string): Promise<string> {
    const body = await this.request<{ ok: boolean; event_id: string }>(
      'POST',
      `/agents/${agent.id}/message`,
      { token: agent.apiKey, body: { room_id: roomId, content } }
    );
    return body.event_id;
  }

  /**
   * `POST /agents/{id}/rooms/{room_id}/media` — post one file to a room as the
   * agent (multipart, part `file`). Returns the media URI it was stored under.
   */
  async uploadMedia(
    agent: RegisteredAgent,
    roomId: string,
    file: { name: string; bytes: Uint8Array<ArrayBuffer>; contentType: string }
  ): Promise<{ eventId: string; mxc: string }> {
    const path = `/agents/${agent.id}/rooms/${roomId}/media`;
    assertAllowed(this.environment, 'POST', path);
    const form = new FormData();
    form.append('file', new Blob([file.bytes], { type: file.contentType }), file.name);
    const response = await fetch(`${this.apiUrl}${path}`, {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        Authorization: `Bearer ${agent.apiKey}`,
        ...this.requestId(),
      },
      body: form,
      redirect: 'manual',
      signal: AbortSignal.timeout(30_000),
    });
    const text = await response.text();
    if (!response.ok) throw new SwitchHttpError('POST', path, response.status, text);
    const body = JSON.parse(text) as { event_id: string; mxc: string };
    return { eventId: body.event_id, mxc: body.mxc };
  }

  /**
   * `GET /agents/{id}/rooms/{room_id}/media?mxc=` — an attachment's bytes, and
   * the headers that name it, as the agent's session host downloads it.
   */
  async downloadMedia(
    agent: RegisteredAgent,
    roomId: string,
    mxc: string
  ): Promise<{ bytes: Uint8Array; contentType: string; contentDisposition: string }> {
    const path = `/agents/${agent.id}/rooms/${roomId}/media?mxc=${encodeURIComponent(mxc)}`;
    assertAllowed(this.environment, 'GET', path);
    const response = await fetch(`${this.apiUrl}${path}`, {
      headers: { Authorization: `Bearer ${agent.apiKey}`, ...this.requestId() },
      redirect: 'manual',
      signal: AbortSignal.timeout(30_000),
    });
    if (!response.ok) {
      throw new SwitchHttpError('GET', path, response.status, await response.text());
    }
    return {
      bytes: new Uint8Array(await response.arrayBuffer()),
      contentType: response.headers.get('content-type') ?? '',
      contentDisposition: response.headers.get('content-disposition') ?? '',
    };
  }

  /**
   * Any agent-bridge request as the agent, answered with its status and body
   * whatever the status: for the checks that a client's mistake is answered
   * with a 4xx that says what was wrong.
   */
  async agentAttempt(
    agent: RegisteredAgent,
    method: 'GET' | 'POST',
    path: string,
    body: unknown
  ): Promise<{ status: number; detail: string }> {
    try {
      await this.request(method, path, { token: agent.apiKey, body: body ?? undefined });
      return { status: 200, detail: '' };
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      return { status: error.status, detail: errorDetail(error.body) };
    }
  }

  /** Like `agentAttempt`, also returning the raw response body text on error. */
  async agentAttemptRaw(
    agent: RegisteredAgent,
    method: 'GET' | 'POST',
    path: string,
    body: unknown
  ): Promise<{ status: number; detail: string; rawBody: string }> {
    try {
      await this.request(method, path, { token: agent.apiKey, body: body ?? undefined });
      return { status: 200, detail: '', rawBody: '' };
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      return { status: error.status, detail: errorDetail(error.body), rawBody: error.body };
    }
  }

  // ── agent bridge: the operations front door ───────────────────────────────

  /**
   * `GET /agents/{id}/ops` — every operation the registry defines, with its
   * parameters, keyed by name. The same registry serves the MCP server, so what this lists is
   * what an agent's session sees as tools.
   */
  async listOperations(agent: RegisteredAgent): Promise<string[]> {
    const body = await this.request<{ operations: Record<string, unknown> }>(
      'GET',
      `/agents/${agent.id}/ops`,
      { token: agent.apiKey }
    );
    return Object.keys(body.operations);
  }

  /**
   * `POST /agents/{id}/ops/{operation}` — run one registry operation as the
   * agent, with `args` as its arguments, and return its `result`. Operations that act on "the room you
   * are connected to" need a live connection and fail without one; the fast
   * lane calls those that take the room as an argument.
   */
  async callOperation<T>(
    agent: RegisteredAgent,
    operation: string,
    args: Record<string, unknown>
  ): Promise<T> {
    const body = await this.request<{ result: T }>('POST', `/agents/${agent.id}/ops/${operation}`, {
      token: agent.apiKey,
      body: args,
    });
    return body.result;
  }

  /** `PUT /gateway/agents/{agent_id}/service-grants/{service}` — set a service grant on an agent. */
  async setServiceGrant(
    agentId: string,
    service: string,
    body: { access?: string; resources: Record<string, unknown> } = {
      access: 'read',
      resources: {},
    }
  ): Promise<void> {
    await this.gateway<unknown>(
      'PUT',
      `/agents/${encodeURIComponent(agentId)}/service-grants/${encodeURIComponent(service)}`,
      body
    );
  }

  /** `GET /agents/{agent_id}/service-grants` — the service grants held by an agent. */
  async agentServiceGrants(agent: RegisteredAgent): Promise<unknown[]> {
    const body = await this.request<{ grants: unknown[] }>(
      'GET',
      `/agents/${encodeURIComponent(agent.id)}/service-grants`,
      { token: agent.apiKey }
    );
    return body.grants;
  }

  /**
   * `POST /agents/{id}/watch/heartbeat` — the room-agnostic "an operator
   * connector is watching this agent" beat. Switch Console pings it while its
   * auto-session watcher is running; it is what makes the agent report DORMANT
   * rather than DISCONNECTED in rooms with no live session.
   */
  async watchHeartbeat(agent: RegisteredAgent): Promise<void> {
    await this.request('POST', `/agents/${agent.id}/watch/heartbeat`, {
      token: agent.apiKey,
      body: {},
    });
  }
}

interface RawRoomSchedule {
  id: string;
  agent_ids: string[];
  text: string;
  paused: boolean;
  next_run_at: string | null;
  last_run_at: string | null;
}

function toRoomSchedule(raw: RawRoomSchedule): RoomSchedule {
  return {
    id: raw.id,
    agentIds: raw.agent_ids,
    text: raw.text,
    paused: raw.paused,
    nextRunAt: raw.next_run_at,
    lastRunAt: raw.last_run_at,
  };
}

interface RawRoom {
  id: string;
  name: string;
  created_at: string;
  bridge_id?: string | null;
  bridge_type?: string | null;
  archived?: boolean;
  external_channel_id?: string | null;
  matrix_room_id?: string | null;
  agent_ids?: string[];
  agent_statuses?: Record<string, unknown>;
}

function toRoomDetail(row: RawRoom): RoomDetail {
  return {
    ...toRoomSummary(row),
    externalChannelId: row.external_channel_id ?? null,
    matrixRoomId: row.matrix_room_id ?? null,
    agentIds: row.agent_ids ?? [],
  };
}

function toRoomSummary(row: RawRoom): RoomSummary {
  return {
    id: row.id,
    name: row.name,
    createdAt: row.created_at,
    bridgeId: row.bridge_id ?? null,
    bridgeType: row.bridge_type ?? null,
    archived: row.archived ?? false,
  };
}

/**
 * The `switch_auth=…` pair out of a response's `Set-Cookie` headers, ready to be
 * sent back as a `Cookie` header. Node exposes multiple `Set-Cookie` headers via
 * `getSetCookie()`; the single-header fallback covers older runtimes.
 */
export function sessionCookieFrom(response: Response): string | null {
  const raw =
    typeof response.headers.getSetCookie === 'function'
      ? response.headers.getSetCookie()
      : [response.headers.get('set-cookie') ?? ''];
  for (const header of raw) {
    const pair = header.split(';', 1)[0]?.trim();
    if (pair?.startsWith('switch_auth=')) return pair;
  }
  return null;
}

export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
