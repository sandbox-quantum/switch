import { randomUUID } from 'node:crypto';
import {
  isPieceDigest,
  pieceDigest,
  SKILL_PIECE_MAX_BYTES,
  type SealedLogin,
  type SkillPiece,
  type SkillRef,
} from '@switch-console/agent-providers';
import { z } from 'zod';
import { ConfigurationError } from './errors';
import type { Logger } from './log';
import {
  type AgentCursor,
  type Assignment,
  assignmentSchema,
  type ControllerConnection,
  type ControllerInfo,
  type ControllerInfoChange,
  controllerConnectionResponseSchema,
  controllerInfoResponseSchema,
  credentialRotateResponseSchema,
  type EnrollRequest,
  type EnrollResponse,
  enrollResponseSchema,
  errorEnvelopeSchema,
  type Operation,
  operationListSchema,
  type OperationProgress,
  operationProgressAnswerSchema,
  type OperationResult,
  operationSchema,
  type Provider,
  keptLoginResponseSchema,
  type SealedLoginResponse,
  sealedLoginResponseSchema,
  PROTOCOL_VERSION,
  type StatusReport,
  type StatusResponse,
  statusResponseSchema,
  type TokenResponse,
  tokenResponseSchema,
} from './schemas';

export const PROTOCOL_HEADER = 'Switch-Controller-Protocol';
/** What this controller declares itself as when it opens the controller stream. */
export const CONTROLLER_CLIENT = 'switch-agent-controller';

export type Fetch = typeof fetch;

/** What the controller needs of a WebSocket; Node's own satisfies it. */
export type SocketLike = Pick<
  WebSocket,
  'addEventListener' | 'removeEventListener' | 'send' | 'close' | 'readyState'
>;

/** Opens a WebSocket with request headers, as Node's does and a browser's does not. */
export type OpenWebSocket = (url: string, headers: Record<string, string>) => SocketLike;

/** Node's WebSocket (Node 22 and newer), which takes request headers. */
export const nodeWebSocket: OpenWebSocket = (url, headers) => {
  const Socket = (
    globalThis as unknown as {
      WebSocket?: new (url: string, init: { headers: Record<string, string> }) => WebSocket;
    }
  ).WebSocket;
  if (!Socket)
    throw new ConfigurationError(
      `The agent controller needs Node 22 or newer to connect to Switch (this is ${process.version}, with no WebSocket).`
    );
  return new Socket(url, { headers });
};

/** The controller's socket, and how to say its token was refused. */
export type OpenedSocket = {
  socket: SocketLike;
  /** The socket was refused with a 401 that is not a revocation: the token went stale. */
  tokenRefused: () => void;
};

/**
 * A refusal from the server, read from its `{"error": {code, message,
 * retryable}}` envelope. A response without one is still an error: it gets a
 * code describing what came back instead.
 */
export class ControllerApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly retryable: boolean,
    readonly retryAfterS: number | null
  ) {
    super(message);
    this.name = 'ControllerApiError';
  }
}

export function isRevoked(error: unknown): boolean {
  return error instanceof ControllerApiError && error.code === 'controller_revoked';
}

/**
 * The controller's owner is suspended. Not a revocation: its credential is
 * kept, and Switch lets the same credential in again once the suspension is
 * lifted, so the controller stops its agents and keeps asking, slowly.
 */
export function isAccountSuspended(error: unknown): boolean {
  return error instanceof ControllerApiError && error.code === 'account_suspended';
}

/** Another instance of this controller took its stream connection over: terminal for this one. */
export function isTakenOver(error: unknown): boolean {
  return error instanceof ControllerApiError && error.code === 'taken_over';
}

/**
 * The server does not speak this controller's protocol. Retrying cannot change
 * that: only a newer controller can, so this one stops and says so.
 */
export function isUpgradeRequired(error: unknown): boolean {
  return error instanceof ControllerApiError && error.code === 'protocol_unsupported';
}

/**
 * The server knows no controller by this credential: it was replaced, or the
 * key behind it was deleted. Retrying the same credential cannot pass, so this
 * one stops; the machine has to be enrolled again.
 */
export function isCredentialRefused(error: unknown): boolean {
  return error instanceof ControllerApiError && error.code === 'invalid_credential';
}

/**
 * The agent bridge URL as given to `enroll`, checked and without a trailing
 * slash. The controller's relay forwards every agent's calls to it with the
 * controller's own token, so it gets the rule the session host applies to
 * its endpoint: HTTPS, or plain HTTP to a loopback server only.
 */
export function normalizeServerUrl(raw: string): string {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new ConfigurationError(
      `'${raw}' is not a URL. Pass the Switch agent bridge URL, e.g. https://switch.example.com.`
    );
  }
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback))
    throw new ConfigurationError(
      `The server URL must use https (plain http is accepted only for a loopback server): ${raw}`
    );
  if (url.username || url.password || url.search || url.hash)
    throw new ConfigurationError(
      'The server URL must not contain credentials, a query or a fragment.'
    );
  return url.href.replace(/\/+$/, '');
}

async function failure(response: Response): Promise<ControllerApiError> {
  const text = await response.text().catch(() => '');
  let body: unknown = null;
  try {
    body = JSON.parse(text);
  } catch {
    body = null;
  }
  const envelope = errorEnvelopeSchema.safeParse(body);
  if (envelope.success) {
    const { code, message, retryable, retry_after_s } = envelope.data.error;
    return new ControllerApiError(response.status, code, message, retryable, retry_after_s ?? null);
  }
  const retryable = response.status >= 500 || response.status === 429;
  // The agent bridge's own refusals: `{"detail": {code, message}}`, as its
  // connection routes answer.
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === 'object' && detail !== null) {
    const { code, message } = detail as { code?: unknown; message?: unknown };
    if (typeof code === 'string' && code)
      return new ControllerApiError(
        response.status,
        code,
        typeof message === 'string' ? message : text.slice(0, 300),
        retryable,
        null
      );
  }
  return new ControllerApiError(
    response.status,
    retryable ? 'internal' : 'unexpected_response',
    `HTTP ${response.status} without an error envelope${text ? `: ${text.slice(0, 300)}` : ''}`,
    retryable,
    null
  );
}

async function parsed<S extends z.ZodType>(response: Response, schema: S): Promise<z.infer<S>> {
  const body: unknown = await response.json();
  const result = schema.safeParse(body);
  if (!result.success)
    throw new ControllerApiError(
      response.status,
      'invalid_response',
      `The server's response to ${response.url || 'a request'} does not match the controller protocol: ${result.error.message}`,
      false,
      null
    );
  return result.data;
}

function headers(extra: Record<string, string>): Record<string, string> {
  return {
    [PROTOCOL_HEADER]: String(PROTOCOL_VERSION),
    Accept: 'application/json',
    ...extra,
  };
}

/** Public: authenticates through the enrollment code in the body. */
export async function enroll(
  fetchImpl: Fetch,
  server: string,
  body: EnrollRequest
): Promise<EnrollResponse> {
  const response = await fetchImpl(`${server}/v1/management/controllers/enroll`, {
    method: 'POST',
    headers: headers({ 'Content-Type': 'application/json', 'Idempotency-Key': randomUUID() }),
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const error = await failure(response);
    // Every Switch refusal on this route has an envelope. A bare 404 is a
    // server with no such route at all: most often the gateway's own page
    // address, which serves the dashboard and not the agent API.
    if (response.status === 404 && error.code === 'unexpected_response')
      throw new ControllerApiError(
        404,
        'not_switch_api',
        `${server} has no enrollment route (HTTP 404 without a Switch error), so it is probably not the Switch API URL. Use the address the Switch API is reached on (the server's GATEWAY_PUBLIC_URL, shown in the gateway's Add machine dialog), not the gateway page's address.`,
        false,
        null
      );
    throw error;
  }
  return parsed(response, enrollResponseSchema);
}

/** Public: authenticates through the credential in the body. */
export async function exchangeToken(
  fetchImpl: Fetch,
  server: string,
  controllerId: string,
  credential: string
): Promise<TokenResponse> {
  const response = await fetchImpl(
    `${server}/v1/management/controllers/${encodeURIComponent(controllerId)}/token`,
    {
      method: 'POST',
      headers: headers({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ credential }),
    }
  );
  if (!response.ok) throw await failure(response);
  return parsed(response, tokenResponseSchema);
}

/** The shortest lifetime a token is treated as having, so a skewed clock cannot spin. */
const MIN_LIFETIME_MS = 30_000;

/**
 * The controller's access token: exchanged from the credential on first use,
 * and again once 80% of its lifetime has passed or when the server refuses it.
 * Concurrent callers share one exchange.
 */
export class AccessTokens {
  private current: { token: string; refreshAt: number } | null = null;
  private exchanging: Promise<string> | null = null;

  constructor(
    private readonly deps: {
      fetch: Fetch;
      server: string;
      controllerId: string;
      credential: () => Promise<string>;
      now: () => number;
      log: Logger;
    }
  ) {}

  async get(): Promise<string> {
    if (this.current && this.deps.now() < this.current.refreshAt) return this.current.token;
    this.exchanging ??= this.exchange().finally(() => {
      this.exchanging = null;
    });
    return this.exchanging;
  }

  /** Drops the token the server just refused, so the next `get` exchanges again. */
  invalidate(token: string): void {
    if (this.current?.token === token) this.current = null;
  }

  private async exchange(): Promise<string> {
    const issuedAt = this.deps.now();
    const credential = await this.deps.credential();
    const response = await exchangeToken(
      this.deps.fetch,
      this.deps.server,
      this.deps.controllerId,
      credential
    );
    const expiresAt = Date.parse(response.expires_at);
    if (Number.isNaN(expiresAt))
      throw new ControllerApiError(
        200,
        'invalid_response',
        `The token's expires_at '${response.expires_at}' is not a time.`,
        false,
        null
      );
    let lifetime = expiresAt - issuedAt;
    if (lifetime < MIN_LIFETIME_MS) {
      this.deps.log.warn(
        'The access token expires sooner than expected; check this machine’s clock. Refreshing it every 30 s meanwhile.',
        { expiresAt: response.expires_at, localTime: new Date(issuedAt).toISOString() }
      );
      lifetime = MIN_LIFETIME_MS;
    }
    this.current = { token: response.access_token, refreshAt: issuedAt + lifetime * 0.8 };
    return response.access_token;
  }
}

export type AssignmentPull =
  | { kind: 'unchanged' }
  | { kind: 'changed'; assignment: Assignment; etag: string | null };

/** The routes a controller calls with its access token. */
export class ControllerClient {
  constructor(
    private readonly deps: {
      fetch: Fetch;
      server: string;
      controllerId: string;
      /** This controller's version, declared when the stream connection opens. */
      version: string;
      tokens: AccessTokens;
      openWebSocket: OpenWebSocket;
    }
  ) {}

  private get base(): string {
    return `${this.deps.server}/v1/management`;
  }

  private get controllerPath(): string {
    return `${this.base}/controllers/${encodeURIComponent(this.deps.controllerId)}`;
  }

  /**
   * One authenticated request. A 401 other than `controller_revoked` means the
   * token went stale early (a server restart with a new secret, a clock jump),
   * so the credential is exchanged once more and the request retried once.
   */
  async request(
    url: string,
    init: {
      method: string;
      body?: unknown;
      headers?: Record<string, string>;
      signal?: AbortSignal;
    },
    accept: (status: number) => boolean = (status) => status >= 200 && status < 300
  ): Promise<Response> {
    for (let attempt = 0; ; attempt++) {
      const token = await this.deps.tokens.get();
      const response = await this.deps.fetch(url, {
        method: init.method,
        headers: headers({
          Authorization: `Bearer ${token}`,
          ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }),
          ...init.headers,
        }),
        body: init.body === undefined ? undefined : JSON.stringify(init.body),
        signal: init.signal,
      });
      if (accept(response.status)) return response;
      const error = await failure(response);
      if (response.status === 401 && error.code !== 'controller_revoked' && attempt === 0) {
        this.deps.tokens.invalidate(token);
        continue;
      }
      throw error;
    }
  }

  /** Renames this machine and/or changes its description, as its owner can in the gateway. */
  async updateInfo(change: ControllerInfoChange): Promise<ControllerInfo> {
    let response: Response;
    try {
      response = await this.request(this.controllerPath, { method: 'PATCH', body: change });
    } catch (error) {
      // A server from before this route answers with the framework's own
      // refusal, which carries no Switch error envelope.
      if (
        error instanceof ControllerApiError &&
        (error.status === 404 || error.status === 405) &&
        error.code === 'unexpected_response'
      )
        throw new ControllerApiError(
          error.status,
          'not_supported',
          "This Switch server cannot rename a machine from its controller. Change the name and description in the gateway's Devices page instead.",
          false,
          null
        );
      throw error;
    }
    return parsed(response, controllerInfoResponseSchema);
  }

  /**
   * Registers the key this machine's provider logins are sealed to. A server
   * already holding another key for it refuses (409): the machine must be
   * enrolled again to get a new one.
   */
  async registerPublicKey(publicKey: string): Promise<void> {
    await this.request(this.controllerPath, {
      method: 'PATCH',
      body: { public_key: { alg: 'X25519', key: publicKey } },
    });
  }

  /** The provider login given to this machine, still sealed; null when none was given. */
  async sealedLogin(provider: Provider): Promise<SealedLoginResponse | null> {
    const response = await this.request(
      `${this.controllerPath}/provider-credentials/${encodeURIComponent(provider)}`,
      { method: 'GET' },
      (status) => status === 200 || status === 404
    );
    if (response.status === 404) {
      const error = await failure(response);
      if (error.code === 'provider_login_missing') return null;
      throw error;
    }
    return parsed(response, sealedLoginResponseSchema);
  }

  /**
   * Keeps a login this machine renewed (a rotated Codex ChatGPT sign-in),
   * sealed to its own key, in place of revision `replaces`; answers its new
   * revision. Switch refuses (409) when it holds another revision by then.
   */
  async replaceSealedLogin(
    provider: Provider,
    replaces: number,
    sealed: SealedLogin
  ): Promise<number> {
    const response = await this.request(
      `${this.controllerPath}/provider-credentials/${encodeURIComponent(provider)}`,
      { method: 'PUT', body: { sealed, replaces } }
    );
    return (await parsed(response, keptLoginResponseSchema)).revision;
  }

  async rotateCredential(): Promise<string> {
    const response = await this.request(`${this.controllerPath}/credential/rotate`, {
      method: 'POST',
      headers: { 'Idempotency-Key': randomUUID() },
    });
    return (await parsed(response, credentialRotateResponseSchema)).credential;
  }

  async assignment(etag: string | null): Promise<AssignmentPull> {
    const response = await this.request(
      `${this.controllerPath}/assignment`,
      { method: 'GET', headers: etag ? { 'If-None-Match': etag } : {} },
      (status) => status === 200 || status === 304
    );
    if (response.status === 304) return { kind: 'unchanged' };
    return {
      kind: 'changed',
      etag: response.headers.get('ETag'),
      assignment: await parsed(response, assignmentSchema),
    };
  }

  /**
   * One of an agent's skills as a piece, by digest (`skill_index`): refused
   * unread when the server says it is larger than `bytes` allows, and checked
   * against its digest. Throws `ControllerApiError` for an HTTP failure and
   * `SkillPieceError` for a piece that isn't the one asked for.
   */
  async skillPiece(agentId: string, ref: SkillRef & { bytes: number }): Promise<SkillPiece> {
    if (!isPieceDigest(ref.digest) || ref.bytes > SKILL_PIECE_MAX_BYTES)
      throw new SkillPieceError(
        'too_large',
        `The skill ${ref.name} is larger than this machine takes.`
      );
    const response = await this.request(
      `${this.controllerPath}/agents/${encodeURIComponent(agentId)}/skills/${ref.digest}`,
      { method: 'GET' }
    );
    // Base64 is 4/3 of the bytes; the paths and framing fit well inside the rest.
    const most = Math.ceil(ref.bytes / 3) * 4 + 64 * 1024;
    const tooLarge = () =>
      new SkillPieceError('too_large', `The skill ${ref.name} is larger than its index says.`);
    if (Number(response.headers.get('content-length') ?? '0') > most) {
      await response.body?.cancel();
      throw tooLarge();
    }
    const text = await readCapped(response, most, tooLarge);
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new SkillPieceError('fetch_failed', `The skill ${ref.name} came back malformed.`);
    }
    const body = skillPieceResponseSchema.safeParse(parsed);
    if (!body.success)
      throw new SkillPieceError('fetch_failed', `The skill ${ref.name} came back malformed.`);
    const files = new Map<string, Buffer>();
    for (const file of body.data.files) files.set(file.path, Buffer.from(file.bytes, 'base64'));
    const piece = { name: ref.name, digest: ref.digest, files };
    if (pieceDigest(ref.name, files) !== ref.digest)
      throw new SkillPieceError(
        'fetch_failed',
        `The skill ${ref.name} came back as something else.`
      );
    return piece;
  }

  async putStatus(report: StatusReport): Promise<StatusResponse> {
    const response = await this.request(`${this.controllerPath}/status`, {
      method: 'PUT',
      body: report,
    });
    return parsed(response, statusResponseSchema);
  }

  /**
   * Has Switch tell a room, as `agentId`, that a restart cut its turn off:
   * Switch's own text, posted once per turn however often this is called.
   * `unsupported` from a server that predates the route.
   */
  async restartNotice(
    agentId: string,
    notice: { roomId: string; threadId: string | null; turnId: string }
  ): Promise<'posted' | 'unsupported'> {
    try {
      await this.request(
        `${this.controllerPath}/agents/${encodeURIComponent(agentId)}/restart-notice`,
        {
          method: 'POST',
          body: {
            room_id: notice.roomId,
            ...(notice.threadId ? { thread_id: notice.threadId } : {}),
            turn_id: notice.turnId,
          },
        }
      );
      return 'posted';
    } catch (error) {
      // A server from before this route answers with the framework's own
      // refusal, which carries no Switch error envelope.
      if (
        error instanceof ControllerApiError &&
        (error.status === 404 || error.status === 405) &&
        error.code === 'unexpected_response'
      )
        return 'unsupported';
      throw error;
    }
  }

  /**
   * Has Switch tell a room, as `agentId`, that `stopped` of its background
   * processes were stopped when it went to rest: Switch's own text,
   * posted once per `key` however often this is called. `unsupported` from a
   * server that predates the route.
   */
  async restNotice(
    agentId: string,
    notice: { roomId: string; threadId: string | null; key: string; stopped: number }
  ): Promise<'posted' | 'unsupported'> {
    try {
      await this.request(
        `${this.controllerPath}/agents/${encodeURIComponent(agentId)}/rest-notice`,
        {
          method: 'POST',
          body: {
            room_id: notice.roomId,
            ...(notice.threadId ? { thread_id: notice.threadId } : {}),
            key: notice.key,
            stopped: notice.stopped,
          },
        }
      );
      return 'posted';
    } catch (error) {
      if (
        error instanceof ControllerApiError &&
        (error.status === 404 || error.status === 405) &&
        error.code === 'unexpected_response'
      )
        return 'unsupported';
      throw error;
    }
  }

  /**
   * Has Switch tell a room, as `agentId`, that its `!reset` could not be done:
   * Switch's own text, posted once per command however often this is
   * called. `unsupported` from a server that predates the route.
   */
  async resetRefused(
    agentId: string,
    notice: { roomId: string; threadId: string | null; commandId: string }
  ): Promise<'posted' | 'unsupported'> {
    try {
      await this.request(
        `${this.controllerPath}/agents/${encodeURIComponent(agentId)}/reset-refused`,
        {
          method: 'POST',
          body: {
            room_id: notice.roomId,
            ...(notice.threadId ? { thread_id: notice.threadId } : {}),
            command_id: notice.commandId,
          },
        }
      );
      return 'posted';
    } catch (error) {
      if (
        error instanceof ControllerApiError &&
        (error.status === 404 || error.status === 405) &&
        error.code === 'unexpected_response'
      )
        return 'unsupported';
      throw error;
    }
  }

  async pendingOperations(): Promise<Operation[]> {
    const response = await this.request(`${this.controllerPath}/operations?state=pending`, {
      method: 'GET',
    });
    return (await parsed(response, operationListSchema)).operations;
  }

  async claimOperation(operationId: string): Promise<Operation> {
    const response = await this.request(
      `${this.base}/operations/${encodeURIComponent(operationId)}/claim`,
      { method: 'POST', headers: { 'Idempotency-Key': `claim-${operationId}` } }
    );
    return parsed(response, operationSchema);
  }

  /**
   * Renews the operation's lease with a progress report. Answers the code its
   * owner sent since the last one (a browser sign-in's), or null.
   */
  async operationProgress(
    operationId: string,
    progress: OperationProgress
  ): Promise<{ code: string } | null> {
    const response = await this.request(
      `${this.base}/operations/${encodeURIComponent(operationId)}/progress`,
      { method: 'POST', body: progress }
    );
    if (response.status === 204) return null;
    return (await parsed(response, operationProgressAnswerSchema)).input;
  }

  /**
   * Keeps the login a browser sign-in ended with, sealed to this machine's
   * own key, as a login given to it: fetched and opened as any other.
   */
  async keepBrowserLogin(operationId: string, sealed: SealedLogin): Promise<void> {
    await this.request(
      `${this.base}/operations/${encodeURIComponent(operationId)}/provider-login`,
      { method: 'PUT', body: { sealed } }
    );
  }

  async operationResult(operationId: string, result: OperationResult): Promise<void> {
    await this.request(`${this.base}/operations/${encodeURIComponent(operationId)}/result`, {
      method: 'POST',
      body: result,
      headers: { 'Idempotency-Key': `result-${operationId}` },
    });
  }

  private get streamPath(): string {
    return `${this.deps.server}/v1/controllers/${encodeURIComponent(this.deps.controllerId)}`;
  }

  /**
   * Opens a connection for the controller stream, resuming each agent from its
   * cursor. Opening takes over any connection this controller held before.
   */
  async openConnection(
    cursors: Record<string, AgentCursor>,
    signal: AbortSignal
  ): Promise<ControllerConnection> {
    const response = await this.request(`${this.streamPath}/connection`, {
      method: 'POST',
      body: {
        client: CONTROLLER_CLIENT,
        client_version: this.deps.version,
        cursors,
      },
      signal,
    });
    return parsed(response, controllerConnectionResponseSchema);
  }

  /**
   * The socket that carries an open connection: its frames down, the
   * controller's pongs (its beat) up. A refusal arrives on it as a `refused`
   * frame, read by the caller.
   */
  async openSocket(connection: {
    connectionId: string;
    generation: number;
  }): Promise<OpenedSocket> {
    const query = new URLSearchParams({
      connection_id: connection.connectionId,
      generation: String(connection.generation),
    });
    const url = `${this.streamPath.replace(/^http/, 'ws')}/connection/ws?${query}`;
    const token = await this.deps.tokens.get();
    const socket = this.deps.openWebSocket(url, {
      [PROTOCOL_HEADER]: String(PROTOCOL_VERSION),
      Authorization: `Bearer ${token}`,
    });
    return { socket, tokenRefused: () => this.deps.tokens.invalidate(token) };
  }
}

const skillPieceResponseSchema = z.object({
  name: z.string(),
  digest: z.string(),
  files: z.array(z.object({ path: z.string().min(1), bytes: z.string() })).max(1024),
});

/**
 * A downloaded skill piece larger than its index said (`too_large`), or not
 * the one asked for (`fetch_failed`: malformed, or another digest).
 */
export class SkillPieceError extends Error {
  constructor(
    readonly code: 'too_large' | 'fetch_failed',
    message: string
  ) {
    super(message);
    this.name = 'SkillPieceError';
  }
}

/** A response's body as text, refused once it passes `most` bytes, never read whole first. */
async function readCapped(
  response: Response,
  most: number,
  tooLarge: () => Error
): Promise<string> {
  if (!response.body) return '';
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let length = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    length += value.byteLength;
    if (length > most) {
      await reader.cancel();
      throw tooLarge();
    }
    chunks.push(value);
  }
  return Buffer.concat(chunks).toString('utf8');
}
