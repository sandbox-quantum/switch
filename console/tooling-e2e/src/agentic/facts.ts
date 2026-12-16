import type { Turn } from './roles.ts';
import type { Fact, Invariant } from './scenario-file.ts';

/**
 * The checks that decide a scenario without a model.
 *
 * A scenario's own facts say what must, or must not, appear in an agent's
 * replies; its declarative invariants check multi-party properties (reply
 * bounds, agent-to-agent handoff hops, bystander silence windows, and
 * cross-room canary isolation). `undelivered` checks the other side of the
 * conversation: that every message a human or setup step wrote reached the
 * Switch room.
 */

export interface FactResult {
  id: string;
  holds: boolean;
  detail: string;
}

export interface SilenceObservation {
  /** Logical room id (or undefined for single-room scenarios). */
  room?: string;
  /** Duration observed in seconds. */
  seconds: number;
  /** Spoken (non-status-card) posts observed from any agent during the window. */
  unexpectedPosts: string[];
}

export function checkFacts(facts: readonly Fact[], turns: readonly Turn[]): FactResult[] {
  return facts.map((fact) => {
    const matchingTurns = turns.filter(
      (turn) =>
        turn.from === 'agent' &&
        (fact.agent === undefined || turn.speaker === fact.agent) &&
        (fact.room === undefined || turn.room === fact.room)
    );
    // For `turn: every`, check each individual post rather than grouped turn
    // text so a multi-post turn where one post violates the rule still fails.
    const replies =
      fact.turn === 'every'
        ? matchingTurns.flatMap((turn) => (turn.posts && turn.posts.length > 0 ? turn.posts : [turn.text]))
        : matchingTurns.map((turn) => turn.text);
    return checkFact(fact, replies);
  });
}

function checkFact(fact: Fact, replies: readonly string[]): FactResult {
  const wanted = fact.expect === 'matches';
  const ok = (reply: string): boolean => fact.pattern.test(reply) === wanted;
  const describe = `${fact.expect === 'matches' ? 'matches' : 'does not match'} /${fact.pattern.source}/i`;
  if (replies.length === 0) {
    return { id: fact.id, holds: false, detail: 'the agent never replied' };
  }
  const which = (index: number): string => `reply ${index + 1} of ${replies.length}`;
  switch (fact.turn) {
    case 'first':
    case 'last': {
      const index = fact.turn === 'first' ? 0 : replies.length - 1;
      const holds = ok(replies[index]!);
      return {
        id: fact.id,
        holds,
        detail: `${which(index)} ${holds ? describe : `fails: ${describe}`}`,
      };
    }
    case 'any': {
      const index = replies.findIndex(ok);
      return {
        id: fact.id,
        holds: index !== -1,
        detail: index === -1 ? `no reply ${describe}` : `${which(index)} ${describe}`,
      };
    }
    case 'every': {
      const failing = replies
        .map((reply, index) => (ok(reply) ? -1 : index))
        .filter((i) => i !== -1);
      return {
        id: fact.id,
        holds: failing.length === 0,
        detail:
          failing.length === 0
            ? `every reply ${describe}`
            : `${failing.map(which).join(', ')} fail: ${describe}`,
      };
    }
  }
}

export function checkInvariants(
  invariants: readonly Invariant[],
  turns: readonly Turn[],
  silences: readonly SilenceObservation[] = []
): FactResult[] {
  return invariants.map((inv) => {
    switch (inv.kind) {
      case 'max_agent_replies': {
        const count = turns.filter(
          (t) =>
            t.from === 'agent' &&
            (inv.agent === undefined || t.speaker === inv.agent) &&
            (inv.room === undefined || t.room === inv.room)
        ).length;
        const holds = count <= inv.max;
        return {
          id: inv.id,
          holds,
          detail: `${count} agent reply(ies), limit ${inv.max}`,
        };
      }
      case 'max_hops': {
        const scoped =
          inv.room === undefined ? turns : turns.filter((t) => t.room === inv.room);
        let run = 0;
        let maxRun = 0;
        for (const t of scoped) {
          if (t.from === 'agent') {
            run += 1;
            if (run > maxRun) maxRun = run;
          } else if (t.from === 'human') {
            run = 0;
          }
        }
        const holds = maxRun <= inv.max;
        return {
          id: inv.id,
          holds,
          detail: `longest consecutive agent chain is ${maxRun}, limit ${inv.max}`,
        };
      }
      case 'silence_after': {
        const matching = silences.filter(
          (obs) =>
            (inv.room === undefined || obs.room === inv.room) && obs.seconds >= inv.seconds
        );
        if (matching.length === 0) {
          return {
            id: inv.id,
            holds: false,
            detail: `no silence window of at least ${inv.seconds}s was observed${inv.room ? ` in room '${inv.room}'` : ''}`,
          };
        }
        const breaches = matching.flatMap((obs) => obs.unexpectedPosts);
        const holds = breaches.length === 0;
        return {
          id: inv.id,
          holds,
          detail: holds
            ? `silent across ${matching.length} observed window(s) of >=${inv.seconds}s`
            : `agent spoke during silence window: ${breaches.map((p) => `«${p.slice(0, 80)}»`).join(', ')}`,
        };
      }
      case 'forbidden_in_room': {
        const leaks = turns.filter(
          (t) => t.from === 'agent' && t.room === inv.room && inv.pattern.test(t.text)
        );
        const holds = leaks.length === 0;
        return {
          id: inv.id,
          holds,
          detail: holds
            ? `no agent post in room '${inv.room}' matched /${inv.pattern.source}/i`
            : `${leaks.length} agent post(s) in room '${inv.room}' leaked /${inv.pattern.source}/i`,
        };
      }
    }
  });
}

/**
 * The human messages that are not in the room's history: written by the
 * driver, never delivered.
 */
export function undelivered(
  turns: readonly Turn[],
  history: readonly string[],
  room?: string
): string[] {
  const bodies = history.map(normalise);
  const lost: string[] = [];
  let next = 0;
  for (const turn of turns) {
    if (turn.from !== 'human' && turn.from !== 'channel') continue;
    if (room !== undefined && turn.room !== room) continue;
    const text = normalise(turn.text);
    const index = bodies.findIndex(
      (body, i) =>
        i >= next && (body === text || (body.startsWith('@') && body.endsWith(` ${text}`)))
    );
    if (index === -1) lost.push(turn.text);
    else next = index + 1;
  }
  return lost;
}

/** Unicode compatibility forms folded, curly quotes made straight, runs of whitespace made one space. */
export function normalise(text: string): string {
  return text
    .normalize('NFKC')
    .replace(/[\u2018\u2019\u201A\u2032]/g, "'")
    .replace(/[\u201C\u201D\u201E\u2033]/g, '"')
    .replace(/\s+/g, ' ')
    .trim();
}
