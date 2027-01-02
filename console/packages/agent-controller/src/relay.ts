import { createHash, randomBytes } from 'node:crypto';
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { AddressInfo, Socket } from 'node:net';
import type { Duplex } from 'node:stream';
import {
  parseRelayAuthorization,
  RELAY_AUTH_MAX_AGE_MS,
  RELAY_AUTH_MAX_SKEW_MS,
  type ParsedRelayAuthorization,
  RELAY_PROOF_HEADER,
  RELAY_REFUSAL_HEADER,
  RELAY_TOKEN_PREFIX,
  type RelayRefusalCode,
  relayKey,
  relayProof,
  relayRefusalProof,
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
 * proof (`relay-auth` in the agent runtime).
 *
 * A bare bearer relay token, which an agent host from before signing sends, is
 * taken only from an agent whose running host is on an older shared-host
 * bundle than this controller's (`RelayDeps.runsOutdatedHost`): one that
 * outlived a controller upgrade, possibly mid-turn, and is restarted onto this
 * bundle once idle. Its turn's reply still reaches the room, each such request
 * is logged, and once its host runs this bundle, the bearer is refused again.
 * From any other agent, it is refused.
 *
 * The relay's clock is the wall clock, which the agent hosts sign with too. If
 * it steps back to before the relay began listening, the relay counts as
 * listening from then: see `authenticate`.
 */

/** Where a request that is not the hub goes. */
export interface Forwarder {
  forward(
    req: IncomingMessage,
    res: ServerResponse,
    target: { agentId: string; roomId: string | null; path: string }
  ): Promise<void>;
}

/** A refusal the relay proves with the agent's key: the agent host takes it as final. */
export type ProvenRefusal = { status: number; code: RelayRefusalCode; proof: string };

/** Where the hub's upgrades go, with the agent the signature named and the relay's proof for it. */
export interface HubEndpoint {
  /**
   * `proof` must be the first frame on the socket: the agent host sends
   * nothing before it. Null for an agent host from before signing, which
   * expects none (`RelayDeps.runsOutdatedHost`).
   */
  accept(
    agentId: string,
    proof: string | null,
    req: IncomingMessage,
    socket: Duplex,
    head: Buffer
  ): void;
  /** Completes the upgrade only to say the refusal, with its proof, and close. */
  refuse(refusal: ProvenRefusal, req: IncomingMessage, socket: Duplex, head: Buffer): void;
  close(): Promise<void>;
}

export type RelayDeps = {
  log: Logger;
  /** The room of a call for an agent, from the calling session's placement. */
  roomFor: (agentId: string, sessionId: string | null) => string | null;
  forwarder: Forwarder;
  hub: HubEndpoint;
  /**
   * Whether the agent's agent host runs, now, on another shared-host bundle
   * than the one this controller launches (`AgentObservation.outdated`): one
   * from before this controller, which it restarts once idle. Asked for each
   * request that sends a known relay token as a bearer, and only then.
   */
  runsOutdatedHost: (agentId: string) => Promise<boolean>;
  /** The wall clock, which agent hosts sign with: `Date.now` outside tests. */
  now: () => number;
};

class HttpRefusal extends Error {
  constructor(
    readonly status: number,
    readonly detail: unknown,
    /** Set when the relay can prove the refusal with the agent's key. */
    readonly proven?: { code: RelayRefusalCode; proof: string }
  ) {
    super(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
}

/** How many unassigned agents' keys are kept, to prove they are no longer assigned. */
const RETIRED_KEYS = 256;

function hashToken(token: string): string {
  return createHash('sha256').update(token).digest('hex');
}

/**
 * A request this relay accepts: its agent, and the proof every answer to it
 * carries; null for a bearer from an outdated agent host, which reads none.
 */
type Authenticated = { agentId: string; proof: string | null };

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
  /** The keys of agents no longer assigned here, so that refusal can be proved. */
  private readonly retired = new Map<string, Buffer>();
  /** Nonces already taken, with when each may be forgotten: a signed request is good once. */
  private readonly nonces = new Map<string, number>();
  /** Agents whose bare bearer token was refused and logged, so it is logged once. */
  private readonly bearerRefused = new Set<string>();
  /**
   * When this relay began listening, on the wall clock: a request signed
   * before then was made while the port may have been someone else's, and is
   * refused. Moved back if the clock steps back past it (`authenticate`).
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
        if (!res.headersSent) this.send(res, 500, { detail: errorMessage(error) }, {});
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
        this.listeningSince = this.deps.now();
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
    this.retired.delete(agentId);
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
    const key = this.keys.get(agentId);
    this.keys.delete(agentId);
    if (key) {
      this.retired.delete(agentId);
      this.retired.set(agentId, key);
      for (const oldest of this.retired.keys()) {
        if (this.retired.size <= RETIRED_KEYS) break;
        this.retired.delete(oldest);
      }
    }
  }

  // -- HTTP -------------------------------------------------------------------

  /** The agent a request names, with the proof for it, or the refusal for one it does not. */
  private async authenticate(req: IncomingMessage): Promise<Authenticated | HttpRefusal> {
    const auth = req.headers.authorization ?? '';
    if (auth.startsWith('Bearer ')) return this.bearer(auth.slice(7).trim());
    const parsed = parseRelayAuthorization(auth);
    if (!parsed)
      return new HttpRefusal(401, 'The agent controller takes only signed relay requests.');
    const method = req.method ?? 'GET';
    const path = req.url ?? '/';
    const key = this.keys.get(parsed.agentId);
    if (!key) {
      const retired = this.retired.get(parsed.agentId);
      if (retired && relayRequestValid(retired, parsed, method, path))
        return refusal(
          retired,
          parsed,
          'agent_not_assigned',
          'This agent is no longer assigned to this machine.'
        );
      // Without the agent's key, nothing here can be proved: the agent host
      // takes these as it takes a squatter's answer, and retries.
      if (!this.ready)
        return new HttpRefusal(503, 'The agent controller is starting; retry in a moment.');
      return new HttpRefusal(
        401,
        'This agent is not one the agent controller runs, or is no longer assigned to this machine.'
      );
    }
    if (!relayRequestValid(key, parsed, method, path))
      return refusal(
        key,
        parsed,
        'signature_invalid',
        'The request is not signed with a token the agent controller issued for this agent.'
      );
    const now = this.deps.now();
    // The wall clock stepped back past when this relay began listening (an
    // NTP correction, a VM resumed): every new signature would look older
    // than that, so the relay counts as listening from now. This is the one
    // case where a signature made before the relay listened can pass: only
    // one made less long before it than the clock stepped back, and only
    // within the age window and once, as ever. Nothing can step the clock
    // but the machine's administrator.
    if (now < this.listeningSince) {
      this.deps.log.warn(
        'The clock stepped back past when the relay began listening; counting it as listening from now',
        { steppedBackMs: this.listeningSince - now }
      );
      this.listeningSince = now;
    }
    if (parsed.ts < this.listeningSince)
      return refusal(
        key,
        parsed,
        'signature_stale',
        'The request was signed before the agent controller relay was listening; sign it again.'
      );
    if (parsed.ts < now - RELAY_AUTH_MAX_AGE_MS || parsed.ts > now + RELAY_AUTH_MAX_SKEW_MS)
      return refusal(
        key,
        parsed,
        'signature_stale',
        'The request’s signature is too old, or from the future.'
      );
    this.forgetNonces(now);
    if (this.nonces.has(parsed.nonce))
      return refusal(key, parsed, 'signature_reused', 'The request’s signature was already used.');
    this.nonces.set(parsed.nonce, parsed.ts + RELAY_AUTH_MAX_AGE_MS + RELAY_AUTH_MAX_SKEW_MS);
    return { agentId: parsed.agentId, proof: relayProof(key, parsed.nonce) };
  }

  /**
   * A relay token sent as it is, as an agent host from before signing sends
   * it: taken only while the agent's running host is on an older bundle.
   */
  private async bearer(token: string): Promise<Authenticated | HttpRefusal> {
    const hash = hashToken(token);
    const agentId = this.tokens.get(hash);
    if (!agentId && !this.ready)
      return new HttpRefusal(503, 'The agent controller is starting; retry in a moment.');
    if (agentId) {
      const outdated = await this.deps.runsOutdatedHost(agentId).catch((error: unknown) => {
        this.deps.log.error(
          'Could not tell whether an agent host that sent its relay token as a bearer is on an older bundle; refusing it',
          { agentId, error: errorMessage(error) }
        );
        return false;
      });
      if (outdated && this.tokens.get(hash) === agentId) {
        this.deps.log.warn(
          'Took a relay token sent as a bearer, from an agent host on an older bundle; it is restarted onto this controller’s bundle once idle',
          { agentId }
        );
        return { agentId, proof: null };
      }
      if (!this.bearerRefused.has(agentId)) {
        this.bearerRefused.add(agentId);
        this.deps.log.warn(
          'Refused an agent host that sent its relay token as it is, though it does not run on an older bundle',
          { agentId }
        );
      }
    }
    return new HttpRefusal(401, {
      code: 'relay_signature_required',
      message:
        'The agent controller no longer takes a relay token as a bearer: the agent host must sign its requests. Restart the agent host onto this controller’s release.',
    });
  }

  /** Nonces too old to be accepted again anyway. */
  private forgetNonces(now: number): void {
    for (const [nonce, until] of this.nonces) if (until < now) this.nonces.delete(nonce);
  }

  private upgrade(req: IncomingMessage, socket: Duplex, head: Buffer): void {
    // Until the hub takes the socket, an error on it ends only it.
    const ignore = () => {};
    socket.on('error', ignore);
    void this.upgradeAuthenticated(req, socket, head)
      .catch((error: unknown) => {
        this.deps.log.error('The relay failed a hub upgrade', { error: errorMessage(error) });
        socket.destroy();
      })
      .finally(() => socket.off('error', ignore));
  }

  private async upgradeAuthenticated(
    req: IncomingMessage,
    socket: Duplex,
    head: Buffer
  ): Promise<void> {
    const raw = req.url ?? '/';
    const refuse = (status: number, reason: string) => {
      socket.end(`HTTP/1.1 ${status} ${reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`);
    };
    if (!raw.startsWith('/') || raw.startsWith('//') || /[\x00-\x1f\\]/.test(raw))
      return refuse(404, 'Not Found');
    const path = new URL(raw, 'http://relay.invalid').pathname;
    if (path !== HUB_PATH) return refuse(404, 'Not Found');
    const authenticated = await this.authenticate(req);
    if (socket.destroyed) return;
    if (authenticated instanceof HttpRefusal) {
      if (authenticated.proven)
        return this.deps.hub.refuse(
          {
            status: authenticated.status,
            code: authenticated.proven.code,
            proof: authenticated.proven.proof,
          },
          req,
          socket,
          head
        );
      return refuse(
        authenticated.status,
        authenticated.status === 503 ? 'Service Unavailable' : 'Unauthorized'
      );
    }
    this.deps.hub.accept(authenticated.agentId, authenticated.proof, req, socket, head);
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const raw = req.url ?? '';
    if (!raw.startsWith('/') || raw.startsWith('//') || /[\x00-\x1f\\]/.test(raw))
      return this.send(res, 400, { detail: 'The relay serves origin-form paths only.' }, {});
    const url = new URL(raw, 'http://relay.invalid');
    const authenticated = await this.authenticate(req);
    if (authenticated instanceof HttpRefusal)
      return this.send(
        res,
        authenticated.status,
        { detail: authenticated.detail },
        authenticated.proven
          ? {
              [RELAY_PROOF_HEADER]: authenticated.proven.proof,
              [RELAY_REFUSAL_HEADER]: authenticated.proven.code,
            }
          : {}
      );
    const { agentId, proof } = authenticated;
    // On every answer to this request, the forwarded ones included: the agent
    // host reads none without it.
    if (proof !== null) res.setHeader(RELAY_PROOF_HEADER, proof);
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
      this.send(res, error.status, { detail: error.detail }, {});
    }
  }

  private checkForwardable(url: URL, raw: string, agentId: string): void {
    const rawPath = raw.split('?')[0]!;
    if (/%2e|%2f|%5c/i.test(rawPath) || !FORWARDED.test(url.pathname))
      throw new HttpRefusal(404, `The agent controller does not relay ${url.pathname}.`);
    const segment = /^\/agents\/([^/]+)\//.exec(url.pathname)?.[1];
    if (segment === undefined) return;
    const named = decodeURIComponent(segment);
    if (named !== agentId && !AGENTLESS_SEGMENTS.has(named))
      throw new HttpRefusal(403, `authenticated as agent ${agentId}, not ${named}`);
  }

  private send(
    res: ServerResponse,
    status: number,
    body: unknown,
    headers: Record<string, string>
  ): void {
    const text = JSON.stringify(body);
    res.writeHead(status, {
      ...headers,
      'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(text),
    });
    res.end(text);
  }
}

/** A 401 the relay proves with `key`, which the agent host signed with too. */
function refusal(
  key: Buffer,
  parsed: ParsedRelayAuthorization,
  code: RelayRefusalCode,
  detail: string
): HttpRefusal {
  return new HttpRefusal(401, detail, {
    code,
    proof: relayRefusalProof(key, parsed.nonce, 401, code),
  });
}

function header(req: Pick<IncomingMessage, 'headers'>, name: string): string | null {
  const value = req.headers[name];
  const text = Array.isArray(value) ? value[0] : value;
  return text ? text : null;
}
