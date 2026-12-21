import {
  type AgentBridgeEvent,
  type ApprovalOutcome,
  EVICTION_TAKEN_OVER,
  type SessionCommand,
  isRelayToken,
  RELAY_REFUSAL_CODES,
  RelayNotProvenError,
  type RelayRefusalCode,
  resignable,
  signRelayRequest,
  type SwitchEventStreamDeps,
} from '@sandboxaq/switch-agent-runtime';
import { WebSocket } from 'ws';
import { z } from 'zod';
import type { SealedLogin } from '../sealed-login';
import type { SecretScope } from '../sealed-secret';
import type { AgentEventStream, AgentStreamDeps, OpenAgentStream } from './agent-host';
import type { SecretOpener } from './agent-secrets';
import type { HubValveChannel } from './box/box-valve-client';
import type { ControllerValveMessage } from './box/box-valve-wire';

/**
 * The agent controller's hub, over a WebSocket on the controller's loopback
 * relay: how an agent host in a process of its own (an `isolated` agent) hears
 * its agent's events. The controller holds the agent's connection to Switch
 * and hands each event to the hub; the hub hands it here, one at a time, and
 * counts it taken once this side's handler has resolved, exactly as it does
 * for an agent host in the controller's own process.
 *
 * Every request the hub makes carries an `id` and is answered with `done`;
 * `placements` from this side is answered with `result`, and `open_secret`
 * with `secret`. The agent is the one the upgrade's signature names.
 */
export const HUB_PATH = '/hub';
export const HUB_PROTOCOL = 1;

/** Closes the hub sends. */
export const HUB_CLOSE = {
  /** The controller is stopping or restarting: reconnect soon. */
  restarting: 1012,
  /** A newer agent host for the same agent took the hub over: stand down. */
  takenOver: 4409,
  /** The hello was missing, malformed, or named a protocol the hub does not speak. */
  refused: 4400,
  /** The agent host's side: the server did not prove it is the agent's relay. */
  notProven: 4401,
  /** The relay refused the upgrade, and said why with its proof first (`relay_refused`). */
  relayRefused: 4403,
} as const;

/** How long an agent host waits, once its socket is open, for the relay's proof. */
const PROOF_TIMEOUT_MS = 10_000;
/** How long an agent host waits for the controller to open a secret it asked for. */
export const SECRET_TIMEOUT_MS = 10_000;
/**
 * How long an agent host waits for the close it asked for on a server it did
 * not believe, before it cuts the socket: one that never answers the close
 * must not hold the agent host on it.
 */
export const REFUSED_CLOSE_TIMEOUT_MS = 2_000;

const placementsSchema = z.record(z.string().min(1), z.string().min(1));

export const hubClientMessageSchema = z.discriminatedUnion('type', [
  z.object({
    type: z.literal('hello'),
    protocol: z.number().int(),
    startCursor: z.number().int().nonnegative().nullable(),
    placements: placementsSchema,
    /**
     * On a split box (the controller as its own user): the one-time ticket the
     * launcher handed this host, which the hub spends at this hello.
     */
    ticket: z
      .string()
      .regex(/^[0-9a-f]{32}$/)
      .optional(),
  }),
  z.object({ type: z.literal('done'), id: z.number().int(), error: z.string().optional() }),
  z.object({ type: z.literal('placements'), id: z.number().int(), placements: placementsSchema }),
  /**
   * A secret for the controller to open with its key, for the agent the
   * upgrade names; the hub checks the scope and the sealed value itself.
   */
  z.object({
    type: z.literal('open_secret'),
    id: z.number().int(),
    scope: z.unknown(),
    sealed: z.unknown(),
  }),
]);
export type HubClientMessage = z.infer<typeof hubClientMessageSchema>;

export type HubGap = Parameters<SwitchEventStreamDeps['onGap']>[0];

export type HubServerMessage =
  /**
   * First on every socket the relay accepts with a signed upgrade
   * (`relay-auth` in the agent runtime): its proof over the upgrade's nonce.
   * Nothing is sent to the hub, and nothing from it is acted on, before it.
   */
  | { type: 'relay_proof'; proof: string }
  /**
   * In place of `relay_proof`, then a close (`HUB_CLOSE.relayRefused`): the
   * relay refused the upgrade, with its proof over the upgrade's nonce, status
   * and code (`relayRefusalProof`).
   */
  | { type: 'relay_refused'; status: number; code: RelayRefusalCode; proof: string }
  | { type: 'connected' }
  | { type: 'disconnected'; error: string }
  | { type: 'event'; id: number; event: AgentBridgeEvent }
  | { type: 'gap'; id: number; gap: HubGap }
  | { type: 'session_command'; id: number; command: SessionCommand }
  | { type: 'approval_outcome'; id: number; outcome: ApprovalOutcome }
  | { type: 'room_gone'; id: number; roomId: string; sessionId: string }
  | { type: 'result'; id: number; error?: string; refusedRooms?: string[] }
  /** The answer to `open_secret`: the value, or why it did not open. */
  | { type: 'secret'; id: number; value: string }
  | { type: 'secret'; id: number; error: string }
  /** Box mode: the box valve, handled beside the events, never queued behind them. */
  | ControllerValveMessage;

const INITIAL_BACKOFF_MS = 250;
const MAX_BACKOFF_MS = 5_000;

/**
 * Opens the agent's stream on the controller's hub at `url`
 * (`ws://127.0.0.1:<relay port>/hub`), with the relay token the agent host
 * was given.
 */
/**
 * What a box's agent host adds to its hub connection (`box/box-valve-client`),
 * given only in box mode: the box valve riding on the same connection, and on
 * a split box the launcher's one-time ticket for each hello.
 */
export type HubStreamBox = {
  /** Outlives each socket, so the host's valve keeps its handlers across reconnects. */
  valveChannel: HubValveChannel;
  /**
   * On a split box: waits for the one-time ticket the launcher hands this
   * host, for each hello; undefined if none came in time, and the hello waits
   * for the next try.
   */
  ticket?: () => Promise<string | undefined>;
};

/**
 * `secrets`, given when the controller names itself in the agent's
 * credentials: its sessions' secrets are opened by that controller over the
 * hub, and their files kept under its id.
 */
export function openHubStream(
  url: string,
  box?: HubStreamBox,
  secrets?: { controllerId: string }
): OpenAgentStream {
  let current: HubEventStream | null = null;
  const open = (deps: AgentStreamDeps) => (current = new HubEventStream(url, deps, box));
  const openSecret: SecretOpener | undefined = secrets
    ? Object.assign(
        async (grant: { scope: SecretScope; sealed: SealedLogin }) => {
          if (!current) throw new Error('the agent controller hub is not open yet');
          return current.openSecret(grant);
        },
        { controllerId: secrets.controllerId }
      )
    : undefined;
  return Object.assign(open, {
    ...(box ? { valveChannel: box.valveChannel } : {}),
    ...(openSecret ? { openSecret } : {}),
  });
}

class HubEventStream implements AgentEventStream {
  /** The agent host, not Switch, tells a room when it starts a session for it. */
  readonly announcesSessionStarts = true;
  /** The controller's relay names each call's room from the placements. */
  readonly placementsNameCallRooms = true;
  private started = false;
  private socket: WebSocket | null = null;
  /** The last sequence this side has handled; sent on every hello. */
  private cursor: number | null;
  private placements: Record<string, string> = {};
  private nextId = 0;
  private readonly placementCalls = new Map<
    number,
    (answer: { error?: string; refusedRooms?: string[] }) => void
  >();
  private readonly secretCalls = new Map<
    number,
    (answer: { value: string } | { error: string }) => void
  >();
  /** Requests are handled one at a time, in the order they came. */
  private handling: Promise<void> = Promise.resolve();
  private standingDown = false;

  constructor(
    private readonly url: string,
    private readonly deps: AgentStreamDeps,
    private readonly box: HubStreamBox | undefined
  ) {
    this.cursor = deps.startCursor ?? null;
  }

  start(): void {
    if (this.started) return;
    this.started = true;
    void this.run();
  }

  // Switch decides who may start a session from the agent's binding.
  setSpawnCapable(): void {}

  async replacePlacements(placements: Record<string, string>): Promise<{ refusedRooms: string[] }> {
    this.placements = { ...placements };
    const socket = this.socket;
    // Not connected: the next hello carries them, but until then the relay
    // names no room for the sessions they move.
    if (!socket || socket.readyState !== WebSocket.OPEN)
      throw new Error(
        'the agent controller hub is not connected; the placements are stated when it reconnects'
      );
    const id = ++this.nextId;
    const answer = await new Promise<{ error?: string; refusedRooms?: string[] }>((resolve) => {
      this.placementCalls.set(id, resolve);
      socket.send(JSON.stringify({ type: 'placements', id, placements }));
    });
    if (answer.error !== undefined) throw new Error(answer.error);
    return { refusedRooms: answer.refusedRooms ?? [] };
  }

  /** Asks the controller to open one of the agent's secrets with its key. */
  openSecret(grant: { scope: SecretScope; sealed: SealedLogin }): Promise<string> {
    const socket = this.socket;
    if (!socket || socket.readyState !== WebSocket.OPEN)
      return Promise.reject(
        new Error('the agent controller hub is not connected, so it could not open it')
      );
    const id = ++this.nextId;
    return new Promise<string>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.secretCalls.delete(id);
        reject(
          new Error(`the agent controller did not open it within ${SECRET_TIMEOUT_MS / 1000} s`)
        );
      }, SECRET_TIMEOUT_MS);
      this.secretCalls.set(id, (answer) => {
        clearTimeout(timer);
        if ('value' in answer && typeof answer.value === 'string') resolve(answer.value);
        else
          reject(
            new Error(
              'error' in answer ? String(answer.error) : 'the agent controller sent no value'
            )
          );
      });
      socket.send(JSON.stringify({ type: 'open_secret', id, ...grant }));
    });
  }

  private async run(): Promise<void> {
    const { signal, log } = this.deps;
    // Only a relay serves the hub, and only a relay token can be signed for it.
    if (!isRelayToken(this.deps.creds.token)) {
      const error =
        'The agent controller hub takes an agent controller relay token, and this agent host was given another credential; it does not connect.';
      log.error(error);
      this.deps.onDisconnected?.({ error });
      return;
    }
    let backoff = INITIAL_BACKOFF_MS;
    let failures = 0;
    while (!signal.aborted && !this.standingDown) {
      // A fresh ticket for every hello on split boxes: one is good once.
      const ticket = this.box?.ticket ? await this.box.ticket() : undefined;
      if (signal.aborted) return;
      if (this.box?.ticket && ticket === undefined) {
        log.warn('No launch ticket from the launcher yet; the agent host waits for one.');
        await sleep(backoff, signal);
        backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
        continue;
      }
      const { code, reason, helloed, refused } = await this.connectOnce(ticket);
      if (signal.aborted) return;
      // The relay proved this refusal: it knows the agent's key, and says
      // this agent host is not, or no longer, one it serves. Asking again
      // gets the same answer; the controller restarts or stops this host.
      if (refused && !resignable(refused)) {
        this.standingDown = true;
        const error = `The agent controller refused this agent host on its hub (${refused}); it no longer connects until it is restarted.`;
        log.error(error);
        this.deps.onDisconnected?.({ error });
        return;
      }
      if (code === HUB_CLOSE.takenOver) {
        this.standingDown = true;
        this.deps.onEvicted({
          code: EVICTION_TAKEN_OVER,
          reason: reason || 'another agent host for this agent took the controller hub over',
          roomId: null,
        });
        return;
      }
      const error = reason || `the agent controller hub closed (${code})`;
      this.deps.onDisconnected?.({ error });
      if (helloed) {
        backoff = INITIAL_BACKOFF_MS;
        failures = 0;
      }
      failures++;
      // The first failure, then powers of two: a long outage costs a few lines.
      if ((failures & (failures - 1)) === 0) {
        if (code === HUB_CLOSE.notProven)
          log.error(`The agent controller hub is not trusted (${error}); retrying.`);
        else log.warn(`The agent controller hub is unreachable (${error}); retrying.`);
      }
      // A stale or reused signature: the next try signs afresh.
      const wait = code === HUB_CLOSE.restarting || refused ? INITIAL_BACKOFF_MS : backoff;
      await sleep(Math.round(wait * (0.5 + Math.random() * 0.5)), signal);
      backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
    }
  }

  /** One socket, from open to close. */
  private connectOnce(ticket?: string): Promise<{
    code: number;
    reason: string;
    helloed: boolean;
    /** The relay's refusal, proved. */
    refused?: RelayRefusalCode;
  }> {
    return new Promise((resolve) => {
      const { token, agentId } = this.deps.creds;
      // The token is never sent: the upgrade is signed, and the relay proves
      // itself before the hello.
      const target = new URL(this.url);
      const signed = signRelayRequest(token, agentId, 'GET', `${target.pathname}${target.search}`);
      const socket = new WebSocket(this.url, {
        headers: { Authorization: signed.authorization },
        followRedirects: false,
      });
      let helloed = false;
      let proven = false;
      let refusal = '';
      let refused: RelayRefusalCode | undefined;
      let settled = false;
      let closeTimer: ReturnType<typeof setTimeout> | undefined;
      const settle = (result: { code: number; reason: string }) => {
        if (settled) return;
        settled = true;
        clearTimeout(proofTimer);
        clearTimeout(closeTimer);
        this.deps.signal.removeEventListener('abort', abort);
        if (this.socket === socket) {
          this.socket = null;
          this.box?.valveChannel.bind(null);
        }
        // The placements a call was sending go again with the next hello.
        for (const call of this.placementCalls.values())
          call({
            error:
              'the agent controller hub closed before it took the placements; they are stated again when it reconnects',
          });
        this.placementCalls.clear();
        for (const call of this.secretCalls.values())
          call({ error: 'the agent controller hub closed before it opened it' });
        this.secretCalls.clear();
        if (refusal) resolve({ code: HUB_CLOSE.notProven, reason: refusal, helloed: false });
        else resolve({ ...result, helloed, ...(refused ? { refused } : {}) });
      };
      /** Closes, and cuts the socket if the server does not answer the close in time. */
      const closeOrCut = (code: number, reason: string) => {
        socket.close(code, reason);
        closeTimer ??= setTimeout(() => {
          socket.terminate();
          settle({ code, reason });
        }, REFUSED_CLOSE_TIMEOUT_MS);
      };
      const refuse = (detail: string, wrongProof: boolean) => {
        refusal = new RelayNotProvenError(target.origin, null, detail, wrongProof).message;
        closeOrCut(HUB_CLOSE.notProven, 'the relay did not prove itself');
      };
      const proofTimer = setTimeout(() => refuse('with no proof in time', false), PROOF_TIMEOUT_MS);
      const abort = () => closeOrCut(1000, 'the agent host is stopping');
      this.deps.signal.addEventListener('abort', abort, { once: true });
      const sayHello = () => {
        helloed = true;
        // Only now: the placements go nowhere the relay has not proved to be.
        this.socket = socket;
        socket.send(
          JSON.stringify({
            type: 'hello',
            protocol: HUB_PROTOCOL,
            startCursor: this.cursor,
            placements: this.placements,
            ...(ticket ? { ticket } : {}),
          })
        );
        this.box?.valveChannel.bind((text) => {
          if (socket.readyState !== WebSocket.OPEN) return false;
          socket.send(text);
          return true;
        });
      };
      socket.addEventListener('message', (message) => {
        if (refusal || refused) return;
        let parsed: HubServerMessage | null;
        try {
          parsed = JSON.parse(String(message.data)) as HubServerMessage | null;
        } catch {
          if (!proven) return refuse('with a first message that is not JSON', false);
          this.deps.log.error('Dropped a message from the agent controller hub that is not JSON');
          return;
        }
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          if (!proven) return refuse('with a first message that is not JSON', false);
          this.deps.log.error('Dropped a message from the agent controller hub that is not JSON');
          return;
        }
        if (!proven) {
          if (parsed.type === 'relay_refused') {
            const code = (RELAY_REFUSAL_CODES as readonly string[]).includes(parsed.code)
              ? parsed.code
              : null;
            if (!code || !signed.provenRefusal(parsed.proof, parsed.status, code))
              return refuse('with a refusal whose proof is wrong', true);
            refused = code;
            clearTimeout(proofTimer);
            // The relay closes the socket itself; one that does not is cut.
            closeOrCut(HUB_CLOSE.relayRefused, code);
            return;
          }
          if (parsed.type !== 'relay_proof')
            return refuse(
              `with ${String((parsed as { type?: unknown }).type)} first, not its proof`,
              false
            );
          if (!signed.proven(parsed.proof)) return refuse('with a proof that is wrong', true);
          proven = true;
          clearTimeout(proofTimer);
          sayHello();
          return;
        }
        if (parsed.type === 'relay_proof' || parsed.type === 'relay_refused') return;
        // An event's handler may itself be waiting on the valve, so valve
        // messages never queue behind events. Off a box, nothing sends one.
        if (parsed.type === 'valve') {
          this.box?.valveChannel.deliver(parsed);
          return;
        }
        if (parsed.type === 'result') {
          const call = this.placementCalls.get(parsed.id);
          this.placementCalls.delete(parsed.id);
          call?.({ error: parsed.error, refusedRooms: parsed.refusedRooms });
          return;
        }
        if (parsed.type === 'secret') {
          const call = this.secretCalls.get(parsed.id);
          this.secretCalls.delete(parsed.id);
          call?.(parsed);
          return;
        }
        this.handling = this.handling.then(() => this.handle(socket, parsed));
      });
      socket.addEventListener('close', (event) =>
        settle({ code: event.code, reason: event.reason })
      );
      // A failed handshake also closes; the close says what happened.
      socket.addEventListener('error', () => {});
    });
  }

  private async handle(socket: WebSocket, message: HubServerMessage): Promise<void> {
    const { deps } = this;
    if (message.type === 'connected') return deps.onConnected?.();
    if (message.type === 'disconnected') return deps.onDisconnected?.({ error: message.error });
    if (
      message.type === 'result' ||
      message.type === 'secret' ||
      message.type === 'valve' ||
      message.type === 'relay_proof' ||
      message.type === 'relay_refused'
    )
      return;
    let error: string | undefined;
    try {
      switch (message.type) {
        case 'event':
          await deps.onEvent(message.event);
          if (typeof message.event.sequence === 'number')
            this.cursor = Math.max(this.cursor ?? 0, message.event.sequence);
          break;
        case 'gap':
          await deps.onGap(message.gap);
          if (message.gap.resumedAt !== undefined) this.cursor = message.gap.resumedAt;
          break;
        case 'session_command':
          await deps.onSessionCommand?.(message.command);
          break;
        case 'approval_outcome':
          await deps.onApprovalOutcome?.(message.outcome);
          break;
        case 'room_gone':
          await deps.onRoomGone?.({ roomId: message.roomId, sessionId: message.sessionId });
          break;
      }
    } catch (failure) {
      error = failure instanceof Error ? failure.message : String(failure);
    }
    if (socket.readyState === WebSocket.OPEN)
      socket.send(JSON.stringify({ type: 'done', id: message.id, ...(error ? { error } : {}) }));
  }
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    }
    signal.addEventListener('abort', done, { once: true });
  });
}
