import { totalmem } from 'node:os';
import { RoomWaitList } from './room-wait';
import { StartLimiter, startConcurrencyFromEnv } from './start-limiter';

/**
 * Room for sessions on a machine outside a box: a person's own computer
 * running Switch Console, an SSH host, or a self-installed agent controller.
 * Each awake session is a session host and its provider CLI, so a machine
 * runs only so many before it runs out of memory. Past that many, a room
 * message that needs a new session waits in the same bounded list a box's
 * do, and its room is told so.
 *
 * Counted across every agent host in this process, as the box valve counts
 * across a box. Sessions of another process on the same machine are not seen.
 */

const MIB = 1024 * 1024;
/** What one awake session is allowed, as the box valve counts it (`box/box-valve.ts`). */
export const SESSION_ALLOWANCE_BYTES = 350 * MIB;
/** What the process running the agent hosts holds at rest, as the box valve counts it. */
export const RESTING_BYTES = 250 * MIB;
/** Memory left out of the count, as on a box: the machine runs other things too. */
export const HEADROOM = 0.25;

export type MachineCap = {
  cap: number;
  /** What the memory formula gives. */
  formula: number;
  /** The setting, when it is set and valid, whether or not it differs. */
  setting: number | null;
  /**
   * What holds a machine whose memory's answer is not applied by itself: the
   * setting when it is valid, the memory's answer when the setting is there
   * but is not a number this takes, and nothing when it is not set at all. A
   * mistyped setting must not read as "no limit".
   */
  applied: number | null;
};

/**
 * The most sessions awake at once on a machine with `memoryBytes`:
 * floor((memory − resting − 25% headroom) ÷ 350 MiB), at least 1, the box
 * valve's formula. `variable` (a positive whole number) replaces it, higher
 * or lower: the machine is its owner's. Anything else is ignored with a
 * warning, never read as "no limit".
 */
export function machineCap(
  memoryBytes: number,
  variable: string,
  env: NodeJS.ProcessEnv = process.env,
  log: Pick<Console, 'warn'> = console
): MachineCap {
  const formula = Math.max(
    1,
    Math.floor((memoryBytes - RESTING_BYTES - HEADROOM * memoryBytes) / SESSION_ALLOWANCE_BYTES)
  );
  const raw = env[variable]?.trim();
  let setting: number | null = null;
  if (raw) {
    const value = /^\d+$/.test(raw) ? Number(raw) : Number.NaN;
    if (Number.isSafeInteger(value) && value > 0) setting = value;
    else
      log.warn(
        `${variable} is not a positive whole number, so it is ignored; the limit comes from this machine's memory (${formula}).`
      );
  }
  return { cap: setting ?? formula, formula, setting, applied: setting ?? (raw ? formula : null) };
}

/** What `SWITCH_MAX_LIVE_SESSIONS` and this machine's memory say about sessions awake at once. */
export function liveSessionCap(
  env: NodeJS.ProcessEnv = process.env,
  log: Pick<Console, 'warn'> = console
): MachineCap {
  return machineCap(totalmem(), 'SWITCH_MAX_LIVE_SESSIONS', env, log);
}

/** A start this machine has no room for: the room's message waits for one. */
export class NoRoomHereError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'NoRoomHereError';
  }
}

/** Posted once to a message's room when it starts waiting. */
export const WAITING_FOR_A_SESSION_MESSAGE =
  "This machine is running all the sessions it has room for right now. I'll start on this as soon as one finishes, so there's no need to send it again.";
/** Posted when a message is let go for waiting too long, or the list being full. */
export const STOPPED_WAITING_FOR_A_SESSION_MESSAGE =
  "I couldn't get a session in time, so I've stopped waiting. Send this again in a little while.";

/**
 * The sessions awake and starting across the agent hosts of this process.
 * Each host says how many of its own are awake; a start holds a place from
 * before its session host is launched until it has connected (or failed), so
 * starts made together cannot all slip under the cap.
 */
export class SessionRoom {
  private readonly hosts = new Map<string, () => number>();
  private starting = 0;

  constructor(readonly cap: number) {
    if (!(cap >= 1)) throw new Error('A session room needs a cap of at least 1.');
  }

  /** Counts `awake` (this host's own sessions up now) until the returned function is called. */
  register(host: string, awake: () => number): () => void {
    this.hosts.set(host, awake);
    return () => {
      if (this.hosts.get(host) === awake) this.hosts.delete(host);
    };
  }

  /** Sessions awake across every registered host. */
  awake(): number {
    let total = 0;
    for (const count of this.hosts.values()) total += count();
    return total;
  }

  /** Awake and starting. */
  get used(): number {
    return this.awake() + this.starting;
  }

  /** Holds a place for one start; false when `cap` are awake or starting already. */
  reserve(): boolean {
    if (this.used >= this.cap) return false;
    this.starting++;
    return true;
  }

  /** Gives a start's place back: its session is up (and counted as awake) or did not start. */
  release(): void {
    if (this.starting > 0) this.starting--;
  }
}

/**
 * The one count every agent host in this process shares. Held to a number
 * only when `SWITCH_MAX_LIVE_SESSIONS` is set: to that number, or to the
 * memory's answer when what it holds is not a number this takes. An idle session stays awake
 * for a day and nothing parks it to make room outside a box, so holding every
 * machine to what its memory gives would turn messages away on a machine
 * whose sessions are all idle. Until the quietest session is parked for a
 * new one, as a box does, the memory's answer is not applied by itself.
 */
export const sessionRoom = new SessionRoom(liveSessionCap().applied ?? Number.POSITIVE_INFINITY);
/** Where their messages wait for room: the box's list, with its limits (20 messages, 10 minutes). */
export const localRoomWaits = new RoomWaitList();
/** Starts at once, when `SWITCH_SESSION_START_CONCURRENCY` limits them; otherwise only the cap does. */
export const localSessionStarts = new StartLimiter(startConcurrencyFromEnv());
