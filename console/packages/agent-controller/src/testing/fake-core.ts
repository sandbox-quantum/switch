import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import type { OpenWebSocket, SocketLike } from '../api';
import type {
  AgentCursor,
  Assignment,
  Operation,
  OperationResult,
  ReasonCode,
  StatusReport,
} from '../schemas';

type Recorded = {
  method: string;
  path: string;
  search: string;
  headers: IncomingMessage['headers'];
  body: unknown;
  /** Bytes in the body, for the routes that only count them. */
  bytes: number;
};

/**
 * A WebSocket held in memory: what the controller sends lands in `received`,
 * and what the fake core sends arrives as `message` events, one per turn of
 * the event loop, in order.
 */
class FakeSocket extends EventTarget {
  readyState = 0;
  readonly url: string;
  readonly headers: Record<string, string>;
  onSend: (data: string) => void = () => {};

  constructor(url: string, headers: Record<string, string>) {
    super();
    this.url = url;
    this.headers = headers;
  }

  send(data: string): void {
    if (this.readyState === 1) this.onSend(String(data));
  }

  close(code = 1000): void {
    this.end(code);
  }

  open(): void {
    this.readyState = 1;
    this.dispatchEvent(new Event('open'));
  }

  deliver(event: string, data: unknown): void {
    if (this.readyState !== 1) return;
    const text = JSON.stringify({ event, data });
    setImmediate(() => {
      if (this.readyState !== 3)
        this.dispatchEvent(Object.assign(new Event('message'), { data: text }));
    });
  }

  /** Closes after whatever was sent before it has arrived. */
  end(code: number): void {
    if (this.readyState >= 2) return;
    this.readyState = 2;
    setImmediate(() => {
      this.readyState = 3;
      this.dispatchEvent(Object.assign(new Event('close'), { code }));
    });
  }
}

type StreamConnection = {
  id: string;
  generation: number;
  cursors: Record<string, AgentCursor>;
  superseded: boolean;
};

/**
 * A stand-in for the Management routes and the controller stream a
 * controller calls, and for the agent routes its relay forwards to, on a
 * loopback port, holding just enough state to answer them. Every value is a
 * placeholder.
 */
export class FakeCore {
  readonly controllerId = 'controller-1';
  credential = 'controller-credential-placeholder';
  enrollmentCode = 'enrollment-code-placeholder';
  tokenLifetimeMs = 60 * 60 * 1000;
  reportWithinS = 60;
  /** What `connection_state` names as `attached_report_within_s`; left out while undefined. */
  attachedReportWithinS: number | undefined = undefined;
  heartbeatIntervalS = 0.05;
  revoked = false;
  /**
   * The controller's owner is suspended: refused with 403 `account_suspended`
   * on everything but the assignment, as Switch refuses it, and let in again
   * with the same credential once this is cleared.
   */
  ownerSuspended = false;
  assignment: Assignment = { revision: 0, agents: [] };
  /** What a skill piece download answers, by digest: its body, sent with no length when `chunked`. */
  skillPieces = new Map<string, { body: string; chunked?: boolean }>();
  /** Each agent's rooms, as `agent.attached` carries them. */
  readonly rooms = new Map<string, string[]>();
  /** Each agent's buffer head, where an agent opened at `"head"` starts. */
  readonly heads = new Map<string, number>();
  readonly requests: Recorded[] = [];
  readonly statusReports: StatusReport[] = [];
  readonly operations = new Map<string, Operation & { state: string }>();
  readonly results = new Map<string, OperationResult>();
  /** Each operation's progress reports, in order. */
  readonly progress = new Map<string, unknown[]>();
  /** A code its owner sent an operation, handed over once on its next progress. */
  readonly signInCodes = new Map<string, string>();
  readonly opens: Record<string, AgentCursor>[] = [];
  readonly beats: Record<string, number>[] = [];
  /** The machine's name and description, as `PATCH .../controllers/{id}` changes them. */
  info: { name: string; description: string | null } = { name: 'laptop', description: null };
  /** The key the controller registered for sealed logins. */
  publicKey: string | null = null;
  /** The logins given to the machine, by provider, as `GET .../provider-credentials/{provider}` answers. */
  readonly sealedLogins = new Map<string, { revision: number; sealed: unknown }>();
  /** What status responses name as `controller_release`; left out while undefined. */
  controllerRelease: unknown = undefined;
  /** What status responses name as `feature_flags`; left out while undefined. */
  featureFlags: unknown = undefined;
  /** What status responses name as `offered_providers`; left out while undefined, as from a server predating it. */
  offeredProviders: readonly string[] | undefined = undefined;
  /** Answers the next request to a path with this, once. */
  readonly scripted: { method: string; path: string; status: number; body: unknown }[] = [];
  /** What `GET .../media` sends, in these chunks; `waitBetween` holds back all but the first. */
  mediaChunks: Buffer[] = [Buffer.from('media-bytes')];
  waitBetweenChunks: Promise<void> | null = null;
  /** Bytes of an upload received so far. */
  uploadReceived = 0;
  private readonly tokens = new Set<string>();
  private issued = 0;
  private generations = 0;
  private current: StreamConnection | null = null;
  private readonly connections = new Map<string, StreamConnection>();
  private readonly streams = new Map<FakeSocket, StreamConnection>();
  private readonly pings = new Set<ReturnType<typeof setInterval>>();
  private server: Server | null = null;
  url = '';

  async start(): Promise<void> {
    this.server = createServer((req, res) => {
      void this.handle(req, res).catch((error: unknown) => {
        if (res.headersSent) return res.destroy();
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(
          JSON.stringify({ error: { code: 'internal', message: String(error), retryable: true } })
        );
      });
    });
    await new Promise<void>((resolve) => this.server!.listen(0, '127.0.0.1', resolve));
    this.url = `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
  }

  async stop(): Promise<void> {
    for (const ping of this.pings) clearInterval(ping);
    for (const stream of this.streams.keys()) stream.end(1001);
    this.server?.closeAllConnections();
    await new Promise<void>((resolve) => this.server?.close(() => resolve()) ?? resolve());
  }

  get tokensIssued(): number {
    return this.issued;
  }

  /** Makes every token issued so far unacceptable, as a server restart with a new secret would. */
  expireTokens(): void {
    this.tokens.clear();
  }

  setAssignment(assignment: Assignment): void {
    this.assignment = assignment;
  }

  get streamCount(): number {
    return this.streams.size;
  }

  get connection(): StreamConnection | null {
    return this.current;
  }

  push(event: string, data: unknown): void {
    for (const stream of this.streams.keys()) stream.deliver(event, data);
  }

  /** An agent's domain event on the controller stream, as Switch wraps it. */
  pushEvent(agentId: string, seq: number, event: Record<string, unknown>): void {
    this.heads.set(agentId, Math.max(seq, this.heads.get(agentId) ?? 0));
    this.push('agent.event', { agent_id: agentId, seq, event: { ...event, sequence: seq } });
  }

  /** Ends the open sockets; the connection itself lives on. */
  closeStreams(code = 1000): void {
    for (const stream of this.streams.keys()) stream.end(code);
    this.streams.clear();
  }

  /** The controller's socket, held by this fake core rather than a server. */
  readonly openWebSocket: OpenWebSocket = (url, headers) => {
    const socket = new FakeSocket(url, headers);
    setImmediate(() => this.attach(socket));
    return socket as unknown as SocketLike;
  };

  private attach(socket: FakeSocket): void {
    const url = new URL(socket.url.replace(/^ws/, 'http'));
    this.requests.push({
      method: 'WS',
      path: url.pathname,
      search: url.search,
      headers: Object.fromEntries(
        Object.entries(socket.headers).map(([name, value]) => [name.toLowerCase(), value])
      ),
      body: null,
      bytes: 0,
    });
    socket.open();
    const refuse = (status: number, code: string) => {
      socket.deliver('refused', { status, detail: { code, message: `refused: ${code}` } });
      socket.end(4000 + status);
    };
    if (url.pathname !== `/v1/controllers/${this.controllerId}/connection/ws`)
      return refuse(404, 'not_found');
    const bearer = socket.headers.Authorization?.replace(/^Bearer /, '') ?? '';
    if (this.revoked) return refuse(401, 'controller_revoked');
    if (!this.tokens.has(bearer)) return refuse(401, 'token_expired');
    if (this.ownerSuspended) return refuse(403, 'account_suspended');
    const connection = this.connections.get(url.searchParams.get('connection_id') ?? '');
    if (!connection) return refuse(404, 'unknown_connection');
    if (connection.superseded) return refuse(409, 'taken_over');
    if (Number(url.searchParams.get('generation')) !== connection.generation)
      return refuse(409, 'stale_generation');
    socket.deliver('connection_state', {
      controller_id: this.controllerId,
      assignment_revision: this.assignment.revision,
      report_within_s: this.reportWithinS,
      ...(this.attachedReportWithinS === undefined
        ? {}
        : { attached_report_within_s: this.attachedReportWithinS }),
      connection_id: connection.id,
      generation: connection.generation,
      heartbeat_interval_s: this.heartbeatIntervalS,
    });
    // Every bound agent is attached afresh on each socket, from where the
    // connection was opened.
    for (const agentId of this.bound()) {
      const cursor = connection.cursors[agentId];
      socket.deliver('agent.attached', {
        agent_id: agentId,
        from_seq: typeof cursor === 'number' ? cursor : (this.heads.get(agentId) ?? 0),
        rooms: this.rooms.get(agentId) ?? [],
      });
    }
    this.streams.set(socket, connection);
    const ping = setInterval(() => socket.deliver('ping', {}), this.heartbeatIntervalS * 1000);
    this.pings.add(ping);
    socket.onSend = (data) => {
      const message = JSON.parse(data) as { type?: string; cursors?: Record<string, number> };
      if (message.type !== 'pong') return;
      if (connection.superseded || !this.connections.has(connection.id)) {
        socket.deliver('evicted', {
          code: connection.superseded ? 'taken_over' : 'unknown_connection',
          reason: 'this connection is no longer current',
        });
        socket.end(1000);
        return;
      }
      this.beats.push(message.cursors ?? {});
    };
    socket.addEventListener('close', () => {
      clearInterval(ping);
      this.pings.delete(ping);
      this.streams.delete(socket);
    });
  }

  /** Forgets the connection, as a lapsed heartbeat would: the next attach or beat is a 404. */
  forgetConnection(): void {
    if (this.current) this.connections.delete(this.current.id);
    this.current = null;
    this.closeStreams();
  }

  revoke(): void {
    this.revoked = true;
    this.push('credential.revoked', {});
  }

  /**
   * Suspends the controller's owner as Switch does: its assignment moves on
   * with every agent stopped and it is nudged to pull it, then its stream is
   * ended saying why.
   */
  suspendOwner(): void {
    this.setAssignment({
      revision: this.assignment.revision + 1,
      agents: this.assignment.agents.map((entry) => ({ ...entry, desired_state: 'stopped' })),
    });
    this.ownerSuspended = true;
    for (const stream of this.streams.keys()) {
      stream.deliver('assignment.changed', { revision: this.assignment.revision });
      stream.deliver('evicted', {
        code: 'account_suspended',
        reason: 'the account this controller belongs to is suspended',
      });
      stream.end(1000);
    }
  }

  /** Lifts the owner's suspension; `assignment` is what the controller pulls next. */
  liftOwnerSuspension(assignment: Assignment): void {
    this.assignment = assignment;
    this.ownerSuspended = false;
  }

  addOperation(operation: Operation): void {
    this.operations.set(operation.id, { ...operation, state: 'pending' });
  }

  /** The agents bound here: every running agent assigned to this controller. */
  private bound(): string[] {
    return this.assignment.agents
      .filter((entry) => entry.desired_state === 'running')
      .map((entry) => entry.agent_id)
      .sort();
  }

  private refuse(
    res: ServerResponse,
    status: number,
    code: ReasonCode | string,
    retryable = false
  ) {
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: { code, message: `refused: ${code}`, retryable } }));
  }

  private json(
    res: ServerResponse,
    status: number,
    body: unknown,
    headers: Record<string, string> = {}
  ) {
    res.writeHead(status, { 'Content-Type': 'application/json', ...headers });
    res.end(JSON.stringify(body));
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const url = new URL(req.url ?? '/', this.url);
    const method = req.method ?? 'GET';
    const upload = method === 'POST' && /^\/agents\/[^/]+\/rooms\/[^/]+\/media$/.test(url.pathname);
    let body: unknown = null;
    let bytes = 0;
    const recorded: Recorded = {
      method,
      path: url.pathname,
      search: url.search,
      headers: req.headers,
      body,
      bytes,
    };
    this.requests.push(recorded);
    if (upload) {
      // Counted as it arrives, never held: the relay must stream it.
      this.uploadReceived = 0;
      for await (const chunk of req) {
        this.uploadReceived += (chunk as Buffer).length;
        recorded.bytes = this.uploadReceived;
      }
    } else {
      const chunks: Buffer[] = [];
      for await (const chunk of req) chunks.push(chunk as Buffer);
      const raw = Buffer.concat(chunks);
      bytes = raw.length;
      const text = raw.toString('utf8');
      try {
        body = text ? JSON.parse(text) : null;
      } catch {
        body = text;
      }
      recorded.body = body;
      recorded.bytes = bytes;
    }

    const scripted = this.scripted.findIndex((s) => s.method === method && s.path === url.pathname);
    if (scripted !== -1) {
      const [entry] = this.scripted.splice(scripted, 1);
      if (entry!.body === null) {
        res.writeHead(entry!.status);
        res.end();
      } else this.json(res, entry!.status, entry!.body);
      return;
    }

    const base = `/v1/management/controllers/${this.controllerId}`;
    const streamBase = `/v1/controllers/${this.controllerId}`;
    if (method === 'POST' && url.pathname === '/v1/management/controllers/enroll') {
      const proof = (body as { proof?: { code?: string } }).proof;
      if (proof?.code !== this.enrollmentCode)
        return this.refuse(res, 400, 'enrollment_code_invalid');
      return this.json(res, 201, { controller_id: this.controllerId, credential: this.credential });
    }
    if (method === 'POST' && url.pathname === `${base}/token`) {
      if (this.revoked) return this.refuse(res, 401, 'controller_revoked');
      if ((body as { credential?: string }).credential !== this.credential)
        return this.refuse(res, 401, 'invalid_credential');
      if (this.ownerSuspended) return this.refuse(res, 403, 'account_suspended');
      const token = `access-token-${++this.issued}`;
      this.tokens.add(token);
      return this.json(res, 200, {
        access_token: token,
        expires_at: new Date(Date.now() + this.tokenLifetimeMs).toISOString(),
      });
    }

    const bearer = req.headers.authorization?.replace(/^Bearer /, '') ?? '';
    if (this.revoked) return this.refuse(res, 401, 'controller_revoked');
    if (!this.tokens.has(bearer)) return this.refuse(res, 401, 'token_expired', true);
    if (this.ownerSuspended && !(method === 'GET' && url.pathname === `${base}/assignment`))
      return this.refuse(res, 403, 'account_suspended');

    if (method === 'POST' && url.pathname === `${streamBase}/connection`) {
      const cursors = (body as { cursors: Record<string, AgentCursor> }).cursors;
      // Switch keeps no record of where an agent's sessions are, and refuses one.
      if ('placements' in (body as object)) return this.refuse(res, 422, 'validation_error');
      this.opens.push(cursors);
      if (this.current) {
        this.current.superseded = true;
        for (const [stream, connection] of this.streams)
          if (connection === this.current) {
            stream.deliver('evicted', {
              code: 'taken_over',
              reason: 'another connection of this controller took over',
            });
            stream.end(1000);
          }
      }
      const connection: StreamConnection = {
        id: `stream-connection-${this.connections.size + 1}`,
        generation: ++this.generations,
        cursors,
        superseded: false,
      };
      this.connections.set(connection.id, connection);
      this.current = connection;
      return this.json(res, 201, {
        connection_id: connection.id,
        generation: connection.generation,
        heartbeat_interval_s: this.heartbeatIntervalS,
        agents: this.bound(),
      });
    }
    if (method === 'PATCH' && url.pathname === base) {
      const change = body as {
        name?: string;
        description?: string | null;
        public_key?: { alg: string; key: string };
      };
      if (change.public_key !== undefined) {
        if (this.publicKey !== null && this.publicKey !== change.public_key.key)
          return this.refuse(res, 409, 'validation_error');
        this.publicKey = change.public_key.key;
      }
      if (change.name !== undefined) this.info.name = change.name;
      if (change.description !== undefined) this.info.description = change.description;
      return this.json(res, 200, { id: this.controllerId, ...this.info, state: 'online' });
    }
    const given = url.pathname.match(
      new RegExp(`^${base.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}/provider-credentials/([^/]+)$`)
    );
    if (method === 'GET' && given) {
      // A box model login's id (`model:<model provider>`) comes encoded.
      const provider = decodeURIComponent(given[1]!);
      const login = this.sealedLogins.get(provider);
      if (!login) return this.refuse(res, 404, 'provider_login_missing');
      return this.json(res, 200, { provider, ...login });
    }
    const piece = /\/agents\/[^/]+\/skills\/([0-9a-f]{64})$/.exec(url.pathname);
    if (method === 'GET' && piece && url.pathname.startsWith(`${base}/agents/`)) {
      const answer = this.skillPieces.get(piece[1]!);
      if (!answer) return this.refuse(res, 404, 'not_found');
      if (answer.chunked) {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        for (let at = 0; at < answer.body.length; at += 16 * 1024)
          res.write(answer.body.slice(at, at + 16 * 1024));
        res.end();
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(answer.body);
      return;
    }
    if (method === 'GET' && url.pathname === `${base}/assignment`) {
      const etag = `"${this.assignment.revision}"`;
      if (req.headers['if-none-match'] === etag) {
        res.writeHead(304, { ETag: etag });
        res.end();
        return;
      }
      return this.json(res, 200, this.assignment, { ETag: etag });
    }
    if (method === 'PUT' && url.pathname === `${base}/status`) {
      this.statusReports.push(body as StatusReport);
      return this.json(res, 200, {
        assignment_revision: this.assignment.revision,
        report_within_s: this.reportWithinS,
        ...(this.controllerRelease === undefined
          ? {}
          : { controller_release: this.controllerRelease }),
        ...(this.featureFlags === undefined ? {} : { feature_flags: this.featureFlags }),
        ...(this.offeredProviders === undefined
          ? {}
          : { offered_providers: this.offeredProviders }),
      });
    }
    if (method === 'GET' && url.pathname === `${base}/operations`) {
      return this.json(res, 200, {
        operations: [...this.operations.values()]
          .filter((operation) => operation.state === 'pending')
          .map(({ state: _state, ...operation }) => operation),
      });
    }
    const operation = url.pathname.match(
      /^\/v1\/management\/operations\/([^/]+)\/(claim|progress|result)$/
    );
    if (method === 'POST' && operation) {
      const entry = this.operations.get(decodeURIComponent(operation[1]!));
      if (!entry) return this.refuse(res, 404, 'not_found');
      if (operation[2] === 'claim') {
        if (entry.state === 'cancelled') return this.refuse(res, 410, 'cancelled');
        if (entry.state !== 'pending') return this.refuse(res, 409, 'already_claimed');
        entry.state = 'claimed';
        entry.lease_expires_at = new Date(Date.now() + 5 * 60 * 1000).toISOString();
        const { state: _state, ...claimed } = entry;
        return this.json(res, 200, claimed);
      }
      if (operation[2] === 'result') {
        const result = body as OperationResult;
        this.results.set(entry.id, result);
        entry.state = result.outcome;
      }
      if (operation[2] === 'progress') {
        if (entry.state === 'cancelled') return this.refuse(res, 410, 'cancelled');
        this.progress.set(entry.id, [...(this.progress.get(entry.id) ?? []), body]);
        const code = this.signInCodes.get(entry.id);
        if (code !== undefined) {
          this.signInCodes.delete(entry.id);
          return this.json(res, 200, { input: { code } });
        }
      }
      res.writeHead(204);
      res.end();
      return;
    }
    const kept = url.pathname.match(/^\/v1\/management\/operations\/([^/]+)\/provider-login$/);
    if (method === 'PUT' && kept) {
      const entry = this.operations.get(decodeURIComponent(kept[1]!));
      if (!entry || entry.state !== 'claimed') return this.refuse(res, 409, 'validation_error');
      const provider = String(entry.params.provider);
      const revision = (this.sealedLogins.get(provider)?.revision ?? 0) + 1;
      this.sealedLogins.set(provider, { revision, sealed: (body as { sealed: unknown }).sealed });
      return this.json(res, 200, { provider, revision });
    }

    // Acting as an agent: the agent comes from the header, and must be bound here.
    const actingAs = req.headers['x-switch-agent-id'];
    if (url.pathname.startsWith('/agents/') || url.pathname.startsWith('/agent-sessions/')) {
      if (
        typeof actingAs !== 'string' ||
        !this.assignment.agents.some((entry) => entry.agent_id === actingAs)
      )
        return this.refuse(res, 403, 'not_assigned');
      const media = url.pathname.match(/^\/agents\/([^/]+)\/rooms\/([^/]+)\/media$/);
      if (media && method === 'GET') {
        res.writeHead(200, { 'Content-Type': 'application/octet-stream' });
        for (const [index, chunk] of this.mediaChunks.entries()) {
          if (index > 0 && this.waitBetweenChunks) await this.waitBetweenChunks;
          res.write(chunk);
        }
        res.end();
        return;
      }
      if (media && method === 'POST')
        return this.json(res, 200, { event_id: '$uploaded', received: this.uploadReceived });
      if (method === 'GET' && url.pathname === `/agents/${actingAs}/ops`)
        return this.json(res, 200, {
          operations: {
            post_message: { description: 'Post a message.', input_schema: { type: 'object' } },
          },
        });
      const op = url.pathname.match(/^\/agents\/([^/]+)\/ops\/([^/]+)$/);
      if (op && method === 'POST')
        return this.json(res, 200, {
          result: {
            operation: op[2],
            arguments: body,
            room_id: req.headers['x-switch-room-id'] ?? null,
          },
        });
      return this.json(res, 200, { ok: true, path: url.pathname });
    }
    if (url.pathname.startsWith('/v1/management/controllers/') && !url.pathname.startsWith(base))
      return this.refuse(res, 403, 'forbidden');
    return this.refuse(res, 404, 'not_found');
  }
}
