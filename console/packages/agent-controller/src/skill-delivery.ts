import { dirname } from 'node:path';
import {
  type ManagedSkill,
  pieceOf,
  prunePieces,
  readSkillIndexFile,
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
 * `config.json`, never in it); elsewhere (a runtime without a store, or a
 * host on an older bundle) the bodies go in the config as before.
 *
 * A piece that can't be got never holds back the rest of the agent's
 * config: the skill keeps the version the agent already has, when it has
 * one, or is left out until it comes; the status says which, and that skill
 * alone is tried again with backoff. What the agent has is read from what was
 * written (the index beside its config), so a controller that restarts picks
 * up where it was. Only a store that can't be asked at all (a launcher's link
 * down) holds the agent as it is, since nothing could be written.
 */

/** Waits between tries of a skill that keeps failing, and of a store that can't be asked. */
export const SKILL_RETRY_DELAYS_MS = [30_000, 60_000, 120_000, 240_000, 480_000, 900_000];
/** At most this many downloads at once, each one piece in memory. */
const PARALLEL_DOWNLOADS = 4;

export type SkillsProblemCode =
  | 'too_large'
  | 'unreadable'
  | 'fetch_failed'
  | 'write_failed'
  /** The store couldn't be asked which pieces it holds: the agent keeps its setup. */
  | 'check_failed'
  | 'launcher_outdated'
  | 'host_outdated';

/**
 * What the agent's status says about skills that didn't reach it, by name.
 * `previous`: the agent still runs the version it had of each.
 */
export type SkillsProblem = { code: SkillsProblemCode; names: string[]; previous?: true };

export type Delivered =
  /** The pieces are in the agent's store; the config names them by digest. */
  | { kind: 'index'; index: SkillIndex }
  /** The bodies go in the config, as before pieces. */
  | { kind: 'inline'; skills: ManagedSkill[] }
  /** The store couldn't be asked: keep the agent as it is and try again later. */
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
  /** The index the agent's config was last written with, or null when there is none. */
  written(): Promise<SkillIndex | null>;
}

/**
 * A store in a folder this controller writes, beside the agent's config: `gid`,
 * where the agent host runs as a user of its own, is the group that reads the
 * pieces and never writes them.
 */
export function localPieceStore(path: string, gid?: number): PieceStore {
  return {
    present: (refs) => verifiedPieces(path, refs),
    write: (piece) => writePiece(path, piece, gid === undefined ? {} : { gid }),
    prune: (keep) => prunePieces(path, keep),
    written: async () => (await readSkillIndexFile(dirname(path)))?.index ?? null,
  };
}

/** Why a piece couldn't be got, as the status says it. */
export type PieceFailure = { code: 'too_large' | 'fetch_failed' | 'write_failed' };

export interface SkillDeliveryDeps {
  /** Downloads one piece (`ControllerClient.skillPiece`). */
  fetch(agentId: string, ref: IndexEntry): Promise<SkillPiece>;
  /** How a download's error reads as a status code. */
  classify(error: unknown): PieceFailure['code'];
  /** Has the next assignment pulled in full, not answered from its ETag. */
  refreshAssignment(): void;
  now(): number;
  log: Pick<Logger, 'warn' | 'info'>;
}

type Retry = { at: number; step: number };

/** What `deliver` gave, which becomes the agent's once its config is written (`committed`). */
type Pending = {
  /** Digests the config names; null for inline skills. */
  digests: Set<string> | null;
  index: SkillIndex | null;
  problems: SkillsProblem[];
  /** Whether a piece failed: that skill is tried again. */
  failed: boolean;
  /** The digests the config it replaces names, as it was written. */
  had: Set<string>;
};

export class SkillDelivery {
  /** Per agent, what its status reports. */
  private readonly problems = new Map<string, SkillsProblem[]>();
  /** Per agent whose last written config lacks a skill it should have, when it is tried again. */
  private readonly retries = new Map<string, Retry>();
  /** Per agent whose store couldn't be asked, when, and for which revision. */
  private readonly storeWaits = new Map<string, Retry & { revision: number }>();
  /** Per agent, what `deliver` gave last, not yet written. */
  private readonly pending = new Map<string, Pending>();
  /** Per agent, the index its config was last written with (also on disk beside it). */
  private readonly written = new Map<string, SkillIndex>();
  /** Per agent, the digests written before the last, kept for a host still copying them. */
  private readonly previous = new Map<string, Set<string>>();
  /** Agents whose pieces were checked against their assignment since this controller started. */
  private readonly checked = new Set<string>();
  /**
   * Agents due a retry that the last reconcile didn't start (stopped,
   * resting, failed, taken over): nothing to wake for until a start, by a
   * reconcile or not, delivers to it again (`deliver`).
   */
  private readonly parked = new Set<string>();

  constructor(private readonly deps: SkillDeliveryDeps) {}

  /** What the agent's status reports about its skills, or nothing. */
  problemsOf(agentId: string): SkillsProblem[] {
    return this.problems.get(agentId) ?? [];
  }

  /**
   * Skills left out of an agent's next config after its delivery (an older
   * host that takes them only inline, and only so much): said in its status,
   * once the config is written, with whatever the delivery said.
   */
  noteDropped(agentId: string, problem: SkillsProblem): void {
    const pending = this.pending.get(agentId);
    if (pending) pending.problems = [...pending.problems, problem];
  }

  /**
   * False while the agent's store couldn't be asked for `revision` and its
   * retry isn't due yet. Any other revision goes at once.
   */
  due(agentId: string, revision: number): boolean {
    const wait = this.storeWaits.get(agentId);
    return wait === undefined || wait.revision !== revision || this.deps.now() >= wait.at;
  }

  /** Agents due another try: a skill they lack, or a store that couldn't be asked. */
  retryDue(): Set<string> {
    const now = this.deps.now();
    return new Set(
      [...this.retries, ...this.storeWaits]
        .filter(([, retry]) => now >= retry.at)
        .map(([agentId]) => agentId)
    );
  }

  /**
   * What a reconcile did with the retries due (`retryDue`): one it started
   * is live again, one it didn't is parked, so the controller doesn't wake
   * to pull for it (`wakeDue`). The decision stays reconcile's own.
   */
  planned(due: ReadonlySet<string>, started: ReadonlySet<string>): void {
    for (const agentId of due) {
      if (started.has(agentId)) this.parked.delete(agentId);
      else this.parked.add(agentId);
    }
  }

  /** Agents due a retry that a reconcile would act on: what the controller wakes for. */
  wakeDue(): Set<string> {
    const due = this.retryDue();
    for (const agentId of this.parked) due.delete(agentId);
    return due;
  }

  /** Whether a retry of the agent's skills is waiting out its backoff. */
  waiting(agentId: string): boolean {
    const now = this.deps.now();
    const retry = this.retries.get(agentId);
    const store = this.storeWaits.get(agentId);
    return (retry !== undefined && retry.at > now) || (store !== undefined && store.at > now);
  }

  /** Whether the agent's pieces are still to be checked since this controller started. */
  unchecked(agentId: string): boolean {
    return !this.checked.has(agentId);
  }

  /**
   * Whether the store holds every piece of the agent's assigned set, intact,
   * and the index its config was written with is exactly that set: false when
   * a piece is missing (deleted, or never got), or the index names a skill
   * since removed, an older version, or another split of the agent's own and
   * its rooms', so the agent is published again. Asked once per agent after
   * this controller starts. A store that can't be asked is treated as
   * `deliver` treats it: the agent stays as it is, its status says so, and
   * it is asked again after a wait.
   */
  async check(
    agentId: string,
    definition: Pick<AgentDefinition, 'skills' | 'skill_index'>,
    store: PieceStore
  ): Promise<boolean> {
    const { pool, own, rooms } = poolOf(definition);
    // What a launch with every piece got writes; no skills, no index file.
    const assigned = reindexed(pool, own, rooms, new Map(), new Map());
    try {
      const written = (await store.written()) ?? { skills: [], own: [] };
      const present = pool.length > 0 ? await store.present(pool) : new Set<string>();
      const whole =
        sameIndex(written, assigned) && pool.every((entry) => present.has(entry.digest));
      // Checked once a launch writing its set commits (`committed`); until
      // then it is due a try, and stays due if that launch doesn't land.
      if (whole) this.checked.add(agentId);
      else if (!this.retries.has(agentId))
        this.retries.set(agentId, { at: this.deps.now(), step: -1 });
      return whole;
    } catch (error) {
      this.deps.log.warn('Could not check the agent’s skills on this machine', {
        agentId,
        error: error instanceof Error ? error.message : String(error),
      });
      // Unchecked still: asked again once the wait is up.
      const step = Math.min(
        (this.retries.get(agentId)?.step ?? -1) + 1,
        SKILL_RETRY_DELAYS_MS.length - 1
      );
      this.retries.set(agentId, { at: this.deps.now() + SKILL_RETRY_DELAYS_MS[step]!, step });
      this.problems.set(agentId, [{ code: 'check_failed', names: [] }]);
      return true;
    }
  }

  /**
   * A launch to bring the agent's skills in line didn't land: tried again
   * after the next wait, rather than on every pass.
   */
  launchFailed(agentId: string): void {
    // What its status says: what the delivery said, and any skill the config
    // it still runs lacks, whose launch is what failed.
    const pending = this.pending.get(agentId);
    this.pending.delete(agentId);
    if (pending) {
      const had = pending.had;
      const told = new Set(pending.problems.flatMap((problem) => problem.names));
      const lacking = (pending.index?.skills ?? [])
        .filter((ref) => !had.has(ref.digest) && !told.has(ref.name))
        .map((ref) => ref.name);
      this.problems.set(agentId, [
        ...pending.problems,
        ...(lacking.length > 0 ? [{ code: 'write_failed' as const, names: lacking.sort() }] : []),
      ]);
    }
    const retry = this.retries.get(agentId) ?? { at: 0, step: -1 };
    const step = Math.min(retry.step + 1, SKILL_RETRY_DELAYS_MS.length - 1);
    this.retries.set(agentId, { at: this.deps.now() + SKILL_RETRY_DELAYS_MS[step]!, step });
  }

  /** The agent is gone from this machine. */
  forget(agentId: string): void {
    this.problems.delete(agentId);
    this.retries.delete(agentId);
    this.storeWaits.delete(agentId);
    this.pending.delete(agentId);
    this.written.delete(agentId);
    this.previous.delete(agentId);
    this.checked.delete(agentId);
    this.parked.delete(agentId);
  }

  /**
   * The agent's skills for its next config: written to `store` and named by
   * an index when there is a store, inline otherwise; `wait` only when the
   * store couldn't be asked. A skill whose piece couldn't be got keeps the
   * version the agent has (named by the index its config was last written
   * with), or is left out.
   */
  async deliver(
    agentId: string,
    revision: number,
    definition: Pick<AgentDefinition, 'skills' | 'skill_index'>,
    store: PieceStore | null
  ): Promise<Delivered> {
    const { pool, own, rooms, known } = poolOf(definition);
    // A host that can't read pieces takes skills inline, for every session
    // alike, so it gets only the agent's own: a room's skills would reach
    // sessions in every room. They stay with `read_skill` there.
    const wanted = store ? pool : own.flatMap((at) => (pool[at] ? [pool[at]] : []));
    // Started, by reconcile's plan or not (its owner's restart, a wake): what
    // this delivery leaves due is woken for again.
    this.parked.delete(agentId);
    let present: Set<string>;
    let had: SkillIndex | null = null;
    try {
      if (store) {
        had = this.written.get(agentId) ?? (await store.written());
        // The versions it has are checked too: one may stand in for a newer one.
        present = await store.present(uniqueRefs([...pool, ...(had?.skills ?? [])]));
      } else present = new Set<string>();
    } catch (error) {
      // The store couldn't be asked (a launcher's link down or slow): nothing
      // can be written, so the agent stays as it is, and this is tried again.
      this.deps.log.warn(
        'Could not list the agent’s skills on this machine; it keeps the ones it has',
        { agentId, error: error instanceof Error ? error.message : String(error) }
      );
      return this.waitFor(agentId, revision, { code: 'check_failed', names: [] });
    }
    this.storeWaits.delete(agentId);

    const got = new Map<string, SkillPiece>();
    const failed = new Map<string, PieceFailure['code']>();
    const needed = uniqueRefs(wanted).filter((entry) => !present.has(entry.digest));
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

    // Each skill whose piece failed: the version the agent has, when the store
    // still holds it, or none.
    const standIn = new Map<string, string>();
    const previousNames = new Map<PieceFailure['code'], Set<string>>();
    const missingNames = new Map<PieceFailure['code'], Set<string>>();
    for (const [at, entry] of wanted.entries()) {
      const code = failed.get(entry.digest);
      if (code === undefined) continue;
      // Only the same skill's old version: one of its name in each scope it
      // is in now (own, or that room), never another room's of that name.
      const scopes = scopesOf({ own, rooms }, store ? at : -1);
      const before =
        store && had
          ? had.skills.find(
              (ref, hadAt) =>
                ref.name === entry.name &&
                present.has(ref.digest) &&
                scopes.length > 0 &&
                scopes.every((scope) => scopesOf(had!, hadAt).includes(scope))
            )
          : undefined;
      const names = before ? previousNames : missingNames;
      if (before) standIn.set(entry.digest, before.digest);
      if (!names.has(code)) names.set(code, new Set());
      names.get(code)!.add(entry.name);
    }
    const problems: SkillsProblem[] = [
      ...[...previousNames].map(([code, names]) => ({
        code,
        names: [...names].sort(),
        previous: true as const,
      })),
      ...[...missingNames].map(([code, names]) => ({ code, names: [...names].sort() })),
    ];
    if (failed.size > 0) {
      this.deps.log.warn(
        'Could not get every skill onto this machine; it keeps the version it has or goes without, and tries again',
        { agentId, skills: problems.flatMap((problem) => problem.names) }
      );
      this.deps.refreshAssignment();
    }

    if (!store) {
      const skills: ManagedSkill[] = [];
      for (const entry of wanted) {
        const piece = got.get(entry.digest);
        const skill = piece && skillOfPiece(piece);
        if (skill) skills.push(skill);
      }
      this.pending.set(agentId, {
        digests: null,
        index: null,
        problems,
        failed: failed.size > 0,
        had: new Set(),
      });
      return { kind: 'inline', skills };
    }
    const index = reindexed(pool, own, rooms, failed, standIn);
    this.pending.set(agentId, {
      digests: new Set(index.skills.map((ref) => ref.digest)),
      index,
      problems,
      failed: failed.size > 0,
      had: new Set(had?.skills.map((ref) => ref.digest) ?? []),
    });
    return { kind: 'index', index };
  }

  /**
   * The config `deliver` gave last was written: its skills are the agent's
   * now. What failed is tried again, with backoff; only now may pieces go,
   * and only those neither it nor the set it replaced names (a host may still
   * be copying those). A config that was never written changes nothing here,
   * so a retry whose launch went unanswered is still due. A prune that fails
   * costs nothing but space: it is logged and left for the next one.
   */
  async committed(agentId: string, store: PieceStore | null): Promise<void> {
    const pending = this.pending.get(agentId);
    if (!pending) return;
    this.pending.delete(agentId);
    // What it was written with is known: no check owed after this.
    this.checked.add(agentId);
    this.problems.set(agentId, pending.problems);
    if (pending.failed) {
      const step = Math.min(
        (this.retries.get(agentId)?.step ?? -1) + 1,
        SKILL_RETRY_DELAYS_MS.length - 1
      );
      this.retries.set(agentId, { at: this.deps.now() + SKILL_RETRY_DELAYS_MS[step]!, step });
    } else this.retries.delete(agentId);
    if (!pending.digests || !pending.index || !store) return;
    this.written.set(agentId, pending.index);
    const before = this.previous.get(agentId);
    this.previous.set(agentId, pending.digests);
    if (!before) return;
    try {
      await store.prune(new Set([...pending.digests, ...before]));
    } catch (error) {
      this.deps.log.warn('Could not tidy the agent’s skill pieces; leaving them for next time', {
        agentId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }

  /** The store couldn't be asked: keep the agent as it is, back off, and have a fresh assignment pulled. */
  private waitFor(agentId: string, revision: number, problem: SkillsProblem): Delivered {
    const step = Math.min(
      (this.storeWaits.get(agentId)?.step ?? -1) + 1,
      SKILL_RETRY_DELAYS_MS.length - 1
    );
    this.storeWaits.set(agentId, {
      at: this.deps.now() + SKILL_RETRY_DELAYS_MS[step]!,
      step,
      revision,
    });
    this.deps.refreshAssignment();
    this.problems.set(agentId, [problem]);
    return { kind: 'wait', problem };
  }
}

/** The scopes an index entry is in: `own`, and each room by id. */
function scopesOf(
  index: { own: readonly number[]; rooms?: Record<string, readonly number[]> | undefined },
  at: number
): string[] {
  return [
    ...(index.own.includes(at) ? ['own'] : []),
    ...Object.entries(index.rooms ?? {})
      .filter(([, list]) => list.includes(at))
      .map(([room]) => `room:${room}`),
  ];
}

function uniqueRefs<T extends SkillRef>(refs: T[]): T[] {
  const seen = new Set<string>();
  return refs.filter((ref) => !seen.has(ref.digest) && seen.add(ref.digest));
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

/**
 * The index for the next config: each failed piece named by the version that
 * stands in for it (`standIn`), or left out, the own and room lists pointing
 * at the same skills as before.
 */
/** Whether two indexes name the same skills, in order, the same as the agent's own and each room's. */
function sameIndex(a: SkillIndex, b: SkillIndex): boolean {
  const rooms = (index: SkillIndex) =>
    JSON.stringify(Object.entries(index.rooms ?? {}).sort(([x], [y]) => (x < y ? -1 : 1)));
  return (
    a.skills.length === b.skills.length &&
    a.skills.every(
      (ref, at) => ref.name === b.skills[at]!.name && ref.digest === b.skills[at]!.digest
    ) &&
    JSON.stringify(a.own) === JSON.stringify(b.own) &&
    rooms(a) === rooms(b)
  );
}

function reindexed(
  pool: IndexEntry[],
  own: number[],
  rooms: Record<string, number[]> | undefined,
  failed: Map<string, unknown>,
  standIn: Map<string, string>
): SkillIndex {
  const moved = new Map<number, number>();
  const skills: SkillRef[] = [];
  pool.forEach((entry, at) => {
    const digest = failed.has(entry.digest) ? standIn.get(entry.digest) : entry.digest;
    if (digest === undefined) return;
    moved.set(at, skills.length);
    skills.push({ name: entry.name, digest });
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
