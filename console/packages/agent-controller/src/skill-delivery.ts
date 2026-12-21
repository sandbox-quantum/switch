import {
  type ManagedSkill,
  pieceOf,
  prunePieces,
  type SkillIndex,
  type SkillPiece,
  type SkillRef,
  skillOfPiece,
  verifiedPieces,
  writePiece,
} from '@switch-console/agent-providers';
import type { Logger } from './log';
import type { AgentDefinition } from './schemas';

/**
 * Getting an agent's skills onto this machine, one piece per skill
 * (`skill-pieces.ts` in agent-providers).
 *
 * A server that knows this controller takes pieces sends an index of digests
 * (`skill_index`), and each piece the agent's store lacks is downloaded; an
 * older server sends the bodies inline, which become pieces here. Where the
 * agent host can read pieces, they are written to the agent's store and the
 * config names them by digest (`execution.skillIndex`, written beside
 * `config.json`, never in it); elsewhere (a runtime
 * without a store, or a host on an older bundle) the bodies go in the config
 * as before.
 *
 * Any piece that can't be got fails the attempt: the agent keeps the config,
 * and so the skills, it has, and the attempt is retried with backoff against
 * a freshly pulled assignment. Only a digest that has kept failing for
 * `WAY_OUT_MS`, across at least one fresh assignment that still names it, is
 * published without, so one bad skill can't hold the agent's other changes
 * forever.
 */

/** How long one digest may keep failing before the agent's set goes out without it. */
export const WAY_OUT_MS = 15 * 60_000;
/** Waits between attempts while a piece keeps failing. */
export const SKILL_RETRY_DELAYS_MS = [30_000, 60_000, 120_000, 240_000, 480_000, 900_000];
/** At most this many downloads at once, each one piece in memory. */
const PARALLEL_DOWNLOADS = 4;

export type SkillsProblemCode =
  | 'too_large'
  | 'unreadable'
  | 'fetch_failed'
  | 'write_failed'
  | 'launcher_outdated'
  | 'host_outdated';

/** What the agent's status says about skills that didn't reach it, by name. */
export type SkillsProblem = { code: SkillsProblemCode; names: string[] };

export type Delivered =
  /** The pieces are in the agent's store; the config names them by digest. */
  | { kind: 'index'; index: SkillIndex }
  /** The bodies go in the config, as before pieces. */
  | { kind: 'inline'; skills: ManagedSkill[] }
  /** A piece couldn't be got: keep the agent as it is and try again later. */
  | { kind: 'wait'; problem: SkillsProblem };

type IndexEntry = SkillRef & { bytes: number };

/**
 * Where an agent's pieces are kept, as this controller reaches it: a folder it
 * writes itself (`localPieceStore`), or one a split box's launcher writes for
 * it (`LauncherRunner.pieceStore`).
 */
export interface PieceStore {
  /** Of `refs`, the digests held intact; any damaged one is deleted. */
  present(refs: readonly SkillRef[]): Promise<Set<string>>;
  /** Writes one piece, checked against its digest; resolves once it is there. */
  write(piece: SkillPiece): Promise<void>;
  /** Deletes every piece `keep` doesn't name. */
  prune(keep: ReadonlySet<string>): Promise<void>;
}

/**
 * A store in a folder this controller writes: `gid`, where the agent host runs
 * as a user of its own, is the group that reads the pieces and never writes them.
 */
export function localPieceStore(path: string, gid?: number): PieceStore {
  return {
    present: (refs) => verifiedPieces(path, refs),
    write: (piece) => writePiece(path, piece, gid === undefined ? {} : { gid }),
    prune: (keep) => prunePieces(path, keep),
  };
}

/** Why a piece couldn't be got, as the status says it. */
export type PieceFailure = { code: 'too_large' | 'fetch_failed' | 'write_failed' };

export interface SkillDeliveryDeps {
  /** Downloads one piece (`ControllerClient.skillPiece`). */
  fetch(agentId: string, ref: IndexEntry): Promise<SkillPiece>;
  /** How a download's error reads as a status code. */
  classify(error: unknown): PieceFailure['code'];
  /** Counts the assignments pulled in full; a fresh one moves it on. */
  assignmentSerial(): number;
  /** Has the next assignment pulled in full, not answered from its ETag. */
  refreshAssignment(): void;
  now(): number;
  log: Pick<Logger, 'warn' | 'info'>;
}

type Failing = { since: number; serial: number; code: PieceFailure['code']; name: string };

export class SkillDelivery {
  /** Per agent, the digests failing now and since when. */
  private readonly failing = new Map<string, Map<string, Failing>>();
  /** Per agent, when the next attempt is due after a failure. */
  private readonly backoff = new Map<string, { at: number; step: number }>();
  /** Per agent, what its status reports. */
  private readonly problems = new Map<string, SkillsProblem[]>();
  /** Per agent running without a waived skill, when its next try is due. */
  private readonly waivedRetry = new Map<string, { at: number; step: number }>();
  /** Per agent, the digests of the set `deliver` gave last, not yet committed. */
  private readonly attempt = new Map<string, Set<string>>();
  /** Per agent, the digests of the set published before this one, kept for a host still copying them. */
  private readonly previous = new Map<string, Set<string>>();

  constructor(private readonly deps: SkillDeliveryDeps) {}

  /** What the agent's status reports about its skills, or nothing. */
  problemsOf(agentId: string): SkillsProblem[] {
    return this.problems.get(agentId) ?? [];
  }

  /**
   * Skills left out of an agent's config after its delivery (an older host
   * that takes them only inline, and only so much): said in its status with
   * whatever the delivery said.
   */
  noteDropped(agentId: string, problem: SkillsProblem): void {
    this.problems.set(agentId, [...(this.problems.get(agentId) ?? []), problem]);
  }

  /** False while an agent's last attempt failed and its retry isn't due yet. */
  due(agentId: string): boolean {
    const wait = this.backoff.get(agentId);
    return wait === undefined || this.deps.now() >= wait.at;
  }

  /** Agents running without a waived skill whose next try is due. */
  retryDue(): Set<string> {
    const now = this.deps.now();
    return new Set(
      [...this.waivedRetry, ...this.backoff]
        .filter(([, retry]) => now >= retry.at)
        .map(([agentId]) => agentId)
    );
  }

  /** The agent is gone from this machine. */
  forget(agentId: string): void {
    this.waivedRetry.delete(agentId);
    this.attempt.delete(agentId);
    this.failing.delete(agentId);
    this.backoff.delete(agentId);
    this.problems.delete(agentId);
    this.previous.delete(agentId);
  }

  /**
   * The agent's skills for its next config: written to `store` and named by
   * an index when there is a store, inline otherwise; or `wait` when a piece
   * couldn't be got and the agent keeps what it has.
   */
  async deliver(
    agentId: string,
    definition: Pick<AgentDefinition, 'skills' | 'skill_index'>,
    store: PieceStore | null
  ): Promise<Delivered> {
    const { pool, own, rooms, known } = poolOf(definition);
    const failing = this.failing.get(agentId) ?? new Map<string, Failing>();
    // A digest no longer named is no longer anyone's problem.
    for (const digest of failing.keys())
      if (!pool.some((entry) => entry.digest === digest)) failing.delete(digest);

    let present: Set<string>;
    try {
      present = store ? await store.present(pool) : new Set<string>();
    } catch (error) {
      // The store couldn't be asked (a launcher's link down or slow): a failed
      // attempt, retried with backoff. Not a skill's fault, so it never counts
      // toward going out without one.
      this.deps.log.warn(
        'Could not list the agent’s skills on this machine; it keeps the ones it has',
        {
          agentId,
          error: error instanceof Error ? error.message : String(error),
        }
      );
      return this.waitFor(agentId, { code: 'write_failed', names: [] });
    }
    const got = new Map<string, SkillPiece>();
    const failed = new Map<string, PieceFailure['code']>();
    const needed = pool.filter((entry) => !present.has(entry.digest));
    for (let at = 0; at < needed.length; at += PARALLEL_DOWNLOADS) {
      await Promise.all(
        needed.slice(at, at + PARALLEL_DOWNLOADS).map(async (entry) => {
          let piece = known.get(entry.digest);
          if (!piece) {
            try {
              piece = await this.deps.fetch(agentId, entry);
            } catch (error) {
              failed.set(entry.digest, this.deps.classify(error));
              return;
            }
          }
          if (store) {
            try {
              await store.write(piece);
            } catch (error) {
              this.deps.log.warn('Could not write a skill piece', {
                agentId,
                skill: entry.name,
                error: error instanceof Error ? error.message : String(error),
              });
              failed.set(entry.digest, 'write_failed');
              return;
            }
          } else got.set(entry.digest, piece);
        })
      );
    }

    const now = this.deps.now();
    const serial = this.deps.assignmentSerial();
    for (const [digest, code] of failed) {
      const entry = pool.find((candidate) => candidate.digest === digest)!;
      const before = failing.get(digest);
      failing.set(
        digest,
        before ? { ...before, code } : { since: now, serial, code, name: entry.name }
      );
    }
    for (const digest of [...failing.keys()]) if (!failed.has(digest)) failing.delete(digest);
    this.failing.set(agentId, failing);

    // Only a digest past the way out may be left out; any other failure waits.
    const waived = new Set(
      [...failing]
        .filter(([, f]) => now - f.since >= WAY_OUT_MS && serial > f.serial)
        .map(([d]) => d)
    );
    if ([...failed.keys()].some((digest) => !waived.has(digest))) {
      const problem = problemOf([...failing.values()]);
      this.deps.log.warn(
        'Could not get every skill onto this machine; the agent keeps the ones it has',
        { agentId, skills: problem.names }
      );
      return this.waitFor(agentId, problem);
    }
    this.backoff.delete(agentId);
    if (waived.size > 0) {
      // Out without them: tried again, with backoff, until they come back.
      const step = Math.min(
        (this.waivedRetry.get(agentId)?.step ?? -1) + 1,
        SKILL_RETRY_DELAYS_MS.length - 1
      );
      this.waivedRetry.set(agentId, { at: now + SKILL_RETRY_DELAYS_MS[step]!, step });
    } else this.waivedRetry.delete(agentId);
    this.problems.set(
      agentId,
      waived.size > 0 ? [problemOf([...waived].map((digest) => failing.get(digest)!))] : []
    );

    const kept = pool.filter((entry) => !waived.has(entry.digest));
    if (!store) {
      const skills: ManagedSkill[] = [];
      for (const entry of kept) {
        const skill = skillOfPiece(got.get(entry.digest)!);
        if (skill) skills.push(skill);
      }
      return { kind: 'inline', skills };
    }
    const index = reindexed(pool, own, rooms, waived);
    this.attempt.set(agentId, new Set(kept.map((entry) => entry.digest)));
    return { kind: 'index', index };
  }

  /**
   * The config naming the set `deliver` just gave was written: only now may
   * pieces go, and only those neither it nor the set it replaced names (a
   * host may still be copying those). A controller that restarted doesn't
   * know the set before, so nothing goes until the next commit. A prune that
   * fails costs nothing but space: it is logged and left for the next one.
   */
  async committed(agentId: string, store: PieceStore): Promise<void> {
    const current = this.attempt.get(agentId);
    if (!current) return;
    const previous = this.previous.get(agentId);
    this.previous.set(agentId, current);
    if (!previous) return;
    try {
      await store.prune(new Set([...current, ...previous]));
    } catch (error) {
      this.deps.log.warn('Could not tidy the agent’s skill pieces; leaving them for next time', {
        agentId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }

  /** A failed attempt: keep the agent as it is, back off, and have a fresh assignment pulled. */
  private waitFor(agentId: string, problem: SkillsProblem): Delivered {
    const step = Math.min(
      (this.backoff.get(agentId)?.step ?? -1) + 1,
      SKILL_RETRY_DELAYS_MS.length - 1
    );
    this.backoff.set(agentId, { at: this.deps.now() + SKILL_RETRY_DELAYS_MS[step]!, step });
    this.deps.refreshAssignment();
    this.problems.set(agentId, [problem]);
    return { kind: 'wait', problem };
  }
}

function poolOf(definition: Pick<AgentDefinition, 'skills' | 'skill_index'>): {
  pool: IndexEntry[];
  own: number[];
  rooms: Record<string, number[]> | undefined;
  known: Map<string, SkillPiece>;
} {
  if (definition.skill_index) {
    const { skills, own, rooms } = definition.skill_index;
    return { pool: skills, own, rooms, known: new Map() };
  }
  const known = new Map<string, SkillPiece>();
  const pool: IndexEntry[] = [];
  for (const skill of definition.skills ?? []) {
    const piece = pieceOf({
      name: skill.name,
      content: skill.content,
      ...(skill.files ? { files: skill.files } : {}),
    });
    known.set(piece.digest, piece);
    let bytes = 0;
    for (const data of piece.files.values()) bytes += data.length;
    pool.push({ name: piece.name, digest: piece.digest, bytes });
  }
  return { pool, own: pool.map((_, at) => at), rooms: undefined, known };
}

/** The index without `waived`, its own and room lists pointing at the same pieces as before. */
function reindexed(
  pool: IndexEntry[],
  own: number[],
  rooms: Record<string, number[]> | undefined,
  waived: Set<string>
): SkillIndex {
  const moved = new Map<number, number>();
  const skills: SkillRef[] = [];
  pool.forEach((entry, at) => {
    if (waived.has(entry.digest)) return;
    moved.set(at, skills.length);
    skills.push({ name: entry.name, digest: entry.digest });
  });
  const map = (list: number[]) => list.flatMap((at) => (moved.has(at) ? [moved.get(at)!] : []));
  return {
    skills,
    own: map(own),
    ...(rooms
      ? {
          rooms: Object.fromEntries(Object.entries(rooms).map(([room, list]) => [room, map(list)])),
        }
      : {}),
  };
}

function problemOf(failing: Failing[]): SkillsProblem {
  const code = failing.some((f) => f.code === 'fetch_failed')
    ? 'fetch_failed'
    : failing.some((f) => f.code === 'write_failed')
      ? 'write_failed'
      : 'too_large';
  return { code, names: [...new Set(failing.map((f) => f.name))].sort() };
}
