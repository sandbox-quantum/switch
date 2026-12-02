import { createHash, randomBytes } from 'node:crypto';
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { AddressInfo, Socket } from 'node:net';
import type { Duplex } from 'node:stream';
import {
  parseRelayAuthorization,
  RELAY_AUTH_MAX_AGE_MS,
  RELAY_AUTH_MAX_SKEW_MS,
  RELAY_PROOF_HEADER,
  RELAY_TOKEN_PREFIX,
  relayKey,
  relayProof,
  relayRequestValid,
} from '@sandboxaq/switch-agent-runtime';
import { HUB_PATH } from '@switch-console/agent-providers';
import { errorMessage, type Logger } from './log';

/**
 * The controller's local relay: what each managed agent's host uses as
 * `SWITCH_API_ENDPOINT`, on a loopback port, with a token minted here for each
 * agent.
 *
 * Every call an agent host makes is forwarded to Switch with the controller's
 * access token, the agent named in `X-Switch-Agent-Id`, and the calling
 * session's room in `X-Switch-Room-Id`. No agent holds a Switch credential.
 *
 * An agent host in a process of its own hears its events on the controller's
 * hub, at `/hub` on this same port (`HubSocket`). The relay serves no event
 * stream and no connection of its own: Switch holds one connection, the
 * controller's, for every agent on this machine.
 *
 * The port is loopback TCP, which any local process can bind while the
 * controller restarts, and on a machine several workspaces share that can be
 * another workspace's agent. So the token never crosses it: each request is
 * signed with a key derived from it, and every answer carries this relay's
 * proof (`relay-auth` in the agent runtime). A bare bearer relay token, which
 * an agent host from before sends, is refused.
 */

/** Where a request that is not the hub goes. */
export interface Forwarder {
  forward(
    req: IncomingMessage,
    res: ServerResponse,
    target: { agentId: string; roomId: string | null; path: string }
  ): Promise<void>;
}

/** Where the hub's upgrades go, with the agent the signature named and the relay's proof for it. */
export interface HubEndpoint {
  /** `proof` must be the first frame on the socket: the agent host sends nothing before it. */
  accept(agentId: string, proof: string, req: IncomingMessage, socket: Duplex, head: Buffer): void;
  close(): Promise<void>;
}

export type RelayDeps = {
  log: Logger;
  /** The room of a call for an agent, from the calling session's placement. */
  roomFor: (agentId: string, sessionId: string | null) => string | null;
  forwarder: Forwarder;
  hub: HubEndpoint;
};

class HttpRefusal extends Error {
  constructor(
    readonly status: number,
    readonly detail: unknown
  ) {
    super(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
}

function hashToken(token: string): string {
  return createHash('sha256').update(token).digest('hex');
}

/** A signed request this relay accepts: its agent, and the proof every answer to it carries. */
type Authenticated = { agentId: string; proof: string };

/**
 * The agent protocol's own connection routes, which an agent host from before
 * the hub still calls. Refused rather than forwarded: Switch refuses them to a
 * controller, and the agent host is restarted onto the hub.
 */
const CONNECTION_ROUTE = /^\/agents\/[^/]+\/(events|connection\/[^/]+)$/;
/** The prefixes forwarded to Switch. Anything else, the management routes above all, stays here. */
const FORWARDED = /^\/(agents\/[^/]+\/.+|agent-sessions\/.+|sessions\/.+|version|health)$/;
/** `/agents/<segment>/...` routes whose segment is not an agent. */
const AGENTLESS_SEGMENTS = new Set(['rooms', 'feature-flags']);

export class LocalRelay {
  private server: Server | null = null;
  private port = 0;
  private readonly sockets = new Set<Socket>();
  private readonly tokens = new Map<string, string>();
  private readonly tokenOf = new Map<string, string>();
  /** Each agent's signing key (`relayKey`), derived from its token. */
  private readonly keys = new Map<string, Buffer>();
  /** Nonces already taken, with when each may be forgotten: a signed request is good once. */
  private readonly nonces = new Map<string, number>();
  /** Agents whose bare bearer token was refused and logged, so it is logged once. */
  private readonly bearerRefused = new Set<string>();
  /**
   * When this relay began listening: a request signed before then was made
   * while the port may have been someone else's, and is refused.
   */
  private listeningSince = Number.POSITIVE_INFINITY;
  private ready = false;

  constructor(private readonly deps: RelayDeps) {}

  /** Listens on 127.0.0.1: on `preferredPort` when it is free, so running agent hosts find it again. */
  async start(preferredPort: number | null): Promise<number> {
    const server = createServer((req, res) => {
      void this.handle(req, res).catch((error: unknown) => {
        this.deps.log.error('The relay failed a request', {
          path: req.url,
          error: errorMessage(error),
        });
        if (!res.headersSent) this.send(res, 500, { detail: errorMessage(error) });
        else res.destroy();
      });
    });
    server.on('upgrade', (req, socket, head) => this.upgrade(req, socket, head));
    server.on('connection', (socket) => {
      this.sockets.add(socket);
      socket.on('close', () => this.sockets.delete(socket));
    });
    const listen = (port: number) =>
      new Promise<void>((resolve, reject) => {
        this.listeningSince = Date.now();
        server.once('error', reject);
        server.listen(port, '127.0.0.1', () => {
          server.off('error', reject);
          resolve();
        });
      });
    try {
      await listen(preferredPort ?? 0);
    } catch (error) {
      if (preferredPort === null || (error as NodeJS.ErrnoException).code !== 'EADDRINUSE')
        throw error;
      this.deps.log.warn(
        'The relay port the agents were given is taken; using a new one. Running agents are restarted to pick it up.',
        { port: preferredPort }
      );
      await listen(0);
    }
    this.server = server;
    this.port = (server.address() as AddressInfo).port;
    return this.port;
  }

  get endpoint(): string {
    if (!this.server) throw new Error('The relay is not listening.');
    return `http://127.0.0.1:${this.port}`;
  }

  /** Where an agent host in a process of its own hears its events. */
  get hubUrl(): string {
    if (!this.server) throw new Error('The relay is not listening.');
    return `ws://127.0.0.1:${this.port}${HUB_PATH}`;
  }

  /**
   * Stops serving. The hub's agent hosts are told the controller is
   * restarting, and keep retrying until it is back: they outlive it.
   */
  async close(): Promise<void> {
    await this.deps.hub.close();
    for (const socket of this.sockets) socket.destroy();
    const server = this.server;
    this.server = null;
    if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
  }

  /**
   * Unknown tokens are told to retry (503) until this is called: right after
   * a restart an agent host can reach the relay before the controller has read
   * back its token, and a 401 would stop it for good.
   */
  setReady(): void {
    this.ready = true;
  }

  // -- Agents and tokens ------------------------------------------------------

  /** Accepts `token` for the agent, replacing any token it had. */
  register(agentId: string, token: string): void {
    const previous = this.tokenOf.get(agentId);
    if (previous) this.tokens.delete(previous);
    const hash = hashToken(token);
    this.tokens.set(hash, agentId);
    this.tokenOf.set(agentId, hash);
    this.keys.set(agentId, relayKey(token));
  }

  /** A new token for the agent, replacing any it had. */
  mint(agentId: string): string {
    const token = `${RELAY_TOKEN_PREFIX}${randomBytes(32).toString('base64url')}`;
    this.register(agentId, token);
    return token;
  }

  isRegistered(agentId: string, token: string): boolean {
    return this.tokenOf.get(agentId) === hashToken(token);
  }

  /** Forgets the agent: its token stops working. */
  unregister(agentId: string): void {
    const hash = this.tokenOf.get(agentId);
    if (hash) this.tokens.delete(hash);
    this.tokenOf.delete(agentId);
    this.keys.delete(agentId);
  }

  // -- HTTP -------------------------------------------------------------------

  /** The agent a signed request names, with the proof for it, or the refusal for one it does not. */
  private authenticate(req: IncomingMessage): Authenticated | HttpRefusal {
    const auth = req.headers.authorization ?? '';
    if (auth.startsWith('Bearer ')) {
      const agentId = this.tokens.get(hashToken(auth.slice(7).trim()));
      if (agentId && !this.bearerRefused.has(agentId)) {
        this.bearerRefused.add(agentId);
        this.deps.log.warn(
          'Refused an agent host that sent its relay token as it is: it is from before the relay was authenticated, and is restarted onto this controller’s bundle once idle',
          { agentId }
        );
      }
      return new HttpRefusal(401, {
        code: 'relay_signature_required',
        message:
          'The agent controller no longer takes a relay token as a bearer: the agent host must sign its requests. Restart the agent host onto this controller’s release.',
      });
    }
    const parsed = parseRelayAuthorization(auth);
    if (!parsed)
      return new HttpRefusal(401, 'The agent controller takes only signed relay requests.');
    const key = this.keys.get(parsed.agentId);
    if (!key) {
      if (!this.ready)
        return new HttpRefusal(503, 'The agent controller is starting; retry in a moment.');
      return new HttpRefusal(
        401,
        'This agent is not one the agent controller runs, or is no longer assigned to this machine.'
      );
    }
    const path = req.url ?? '/';
    if (!relayRequestValid(key, parsed, req.method ?? 'GET', path))
      return new HttpRefusal(
        401,
        'The request is not signed with a token the agent controller issued for this agent.'
      );
    const now = Date.now();
    if (parsed.ts < this.listeningSince)
      return new HttpRefusal(
        401,
        'The request was signed before the agent controller relay was listening; sign it again.'
      );
    if (parsed.ts < now - RELAY_AUTH_MAX_AGE_MS || parsed.ts > now + RELAY_AUTH_MAX_SKEW_MS)
      return new HttpRefusal(401, 'The request’s signature is too old, or from the future.');
    this.forgetNonces(now);
    if (this.nonces.has(parsed.nonce))
      return new HttpRefusal(401, 'The request’s signature was already used.');
    this.nonces.set(parsed.nonce, parsed.ts + RELAY_AUTH_MAX_AGE_MS + RELAY_AUTH_MAX_SKEW_MS);
    return { agentId: parsed.agentId, proof: relayProof(key, parsed.nonce) };
  }

  /** Nonces too old to be accepted again anyway. */
  private forgetNonces(now: number): void {
    for (const [nonce, until] of this.nonces) if (until < now) this.nonces.delete(nonce);
  }

  private upgrade(req: IncomingMessage, socket: Duplex, head: Buffer): void {
    const path = new URL(req.url ?? '/', 'http://relay.invalid').pathname;
    const refuse = (status: number, reason: string) => {
      socket.end(`HTTP/1.1 ${status} ${reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`);
    };
    if (path !== HUB_PATH) return refuse(404, 'Not Found');
    const authenticated = this.authenticate(req);
    if (authenticated instanceof HttpRefusal)
      return refuse(
        authenticated.status,
        authenticated.status === 503 ? 'Service Unavailable' : 'Unauthorized'
      );
    this.deps.hub.accept(authenticated.agentId, authenticated.proof, req, socket, head);
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const raw = req.url ?? '';
    if (!raw.startsWith('/') || raw.startsWith('//'))
      return this.send(res, 400, { detail: 'The relay serves origin-form paths only.' });
    const url = new URL(raw, 'http://relay.invalid');
    const authenticated = this.authenticate(req);
    if (authenticated instanceof HttpRefusal)
      return this.send(res, authenticated.status, { detail: authenticated.detail });
    const { agentId, proof } = authenticated;
    // On every answer to this request, the forwarded ones included: the agent
    // host reads none without it.
    res.setHeader(RELAY_PROOF_HEADER, proof);
    try {
      if (CONNECTION_ROUTE.test(url.pathname))
        throw new HttpRefusal(
          410,
          `The agent controller no longer serves the agent connection; its agent hosts hear their events on ${HUB_PATH}. Restart the agent host.`
        );
      this.checkForwardable(url, raw, agentId);
      await this.deps.forwarder.forward(req, res, {
        agentId,
        roomId: this.deps.roomFor(agentId, header(req, 'x-switch-session-id')),
        path: `${url.pathname}${url.search}`,
      });
    } catch (error) {
      if (!(error instanceof HttpRefusal)) throw error;
      this.send(res, error.status, { detail: error.detail });
    }
  }

  private checkForwardable(url: URL, raw: string, agentId: string): void {
    const rawPath = raw.split('?')[0]!;
    if (/%2f|%5c/i.test(rawPath) || !FORWARDED.test(url.pathname))
      throw new HttpRefusal(404, `The agent controller does not relay ${url.pathname}.`);
    const segment = /^\/agents\/([^/]+)\//.exec(url.pathname)?.[1];
    if (segment === undefined) return;
    const named = decodeURIComponent(segment);
    if (named !== agentId && !AGENTLESS_SEGMENTS.has(named))
      throw new HttpRefusal(403, `authenticated as agent ${agentId}, not ${named}`);
  }

  private send(res: ServerResponse, status: number, body: unknown): void {
    const text = JSON.stringify(body);
    res.writeHead(status, {
      'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(text),
    });
    res.end(text);
  }
}

function header(req: Pick<IncomingMessage, 'headers'>, name: string): string | null {
  const value = req.headers[name];
  const text = Array.isArray(value) ? value[0] : value;
  return text ? text : null;
}
