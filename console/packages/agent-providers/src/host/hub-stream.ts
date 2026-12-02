import {
  type AgentBridgeEvent,
  type ApprovalOutcome,
  EVICTION_TAKEN_OVER,
  type SessionCommand,
  isRelayToken,
  RelayNotProvenError,
  signRelayRequest,
  type SwitchEventStreamDeps,
} from '@sandboxaq/switch-agent-runtime';
import { z } from 'zod';
import type { AgentEventStream, AgentStreamDeps, OpenAgentStream } from './agent-host';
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
 * `placements` from this side is answered with `result`. The agent is the one
 * the bearer token names.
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
} as const;

/** How long an agent host waits, once its socket is open, for the relay's proof. */
const PROOF_TIMEOUT_MS = 10_000;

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
  | { type: 'connected' }
  | { type: 'disconnected'; error: string }
  | { type: 'event'; id: number; event: AgentBridgeEvent }
  | { type: 'gap'; id: number; gap: HubGap }
  | { type: 'session_command'; id: number; command: SessionCommand }
  | { type: 'approval_outcome'; id: number; outcome: ApprovalOutcome }
  | { type: 'room_gone'; id: number; roomId: string; sessionId: string }
  | { type: 'result'; id: number; error?: string; refusedRooms?: string[] }
  /** Box mode: the box valve, handled beside the events, never queued behind them. */
  | ControllerValveMessage;

/** Node's WebSocket, which, unlike a browser's, takes request headers. */
type HeaderedWebSocket = new (url: string, init: { headers: Record<string, string> }) => WebSocket;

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

export function openHubStream(url: string, box?: HubStreamBox): OpenAgentStream {
  if (!box) return (deps) => new HubEventStream(url, deps, undefined);
  return Object.assign((deps: AgentStreamDeps) => new HubEventStream(url, deps, box), {
    valveChannel: box.valveChannel,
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
      const { code, reason, helloed } = await this.connectOnce(ticket);
      if (signal.aborted) return;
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
      const wait = code === HUB_CLOSE.restarting ? INITIAL_BACKOFF_MS : backoff;
      await sleep(Math.round(wait * (0.5 + Math.random() * 0.5)), signal);
      backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
    }
  }

  /** One socket, from open to close. */
  private connectOnce(
    ticket?: string
  ): Promise<{ code: number; reason: string; helloed: boolean }> {
    return new Promise((resolve) => {
      const Socket = (globalThis as { WebSocket?: HeaderedWebSocket }).WebSocket;
      if (!Socket) throw new Error('The agent controller hub needs Node 22 or newer.');
      const { token, agentId } = this.deps.creds;
      // The token is never sent: the upgrade is signed, and the relay proves
      // itself before the hello.
      const target = new URL(this.url);
      const signed = signRelayRequest(token, agentId, 'GET', `${target.pathname}${target.search}`);
      const socket = new Socket(this.url, { headers: { Authorization: signed.authorization } });
      let helloed = false;
      let proven = false;
      let refusal = '';
      const refuse = (detail: string) => {
        refusal = new RelayNotProvenError(target.origin, detail).message;
        socket.close(HUB_CLOSE.notProven, 'the relay did not prove itself');
      };
      const proofTimer = setTimeout(() => refuse('no proof in time'), PROOF_TIMEOUT_MS);
      const abort = () => socket.close(1000, 'the agent host is stopping');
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
        if (refusal) return;
        let parsed: HubServerMessage;
        try {
          parsed = JSON.parse(String(message.data)) as HubServerMessage;
        } catch {
          if (!proven) return refuse('its first message is not JSON');
          this.deps.log.error('Dropped a message from the agent controller hub that is not JSON');
          return;
        }
        if (!proven) {
          if (parsed.type !== 'relay_proof')
            return refuse(
              `its first message is ${String((parsed as { type?: unknown }).type)}, not its proof`
            );
          if (!signed.proven(parsed.proof)) return refuse('its proof is wrong');
          proven = true;
          clearTimeout(proofTimer);
          sayHello();
          return;
        }
        if (parsed.type === 'relay_proof') return;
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
        this.handling = this.handling.then(() => this.handle(socket, parsed));
      });
      socket.addEventListener('close', (event) => {
        clearTimeout(proofTimer);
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
        if (refusal) resolve({ code: HUB_CLOSE.notProven, reason: refusal, helloed: false });
        else resolve({ code: event.code, reason: event.reason, helloed });
      });
      // A failed handshake also closes; the close says what happened.
      socket.addEventListener('error', () => {});
    });
  }

  private async handle(socket: WebSocket, message: HubServerMessage): Promise<void> {
    const { deps } = this;
    if (message.type === 'connected') return deps.onConnected?.();
    if (message.type === 'disconnected') return deps.onDisconnected?.({ error: message.error });
    if (message.type === 'result' || message.type === 'valve' || message.type === 'relay_proof')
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
