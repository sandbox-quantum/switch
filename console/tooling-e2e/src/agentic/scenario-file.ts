import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'yaml';
import type { ScenarioHeader } from '../core/scenario.ts';

/**
 * An agentic scenario, as written in `agentic/<id>.yaml`.
 *
 * Supports both classic single-actor scenarios (`persona`, `goal`, `opening`,
 * `max_turns`, optional `room`) and multi-party / adversarial scenarios
 * (`humans`, `agents`, `rooms`, `steps`, `invariants`). Adding a scenario is
 * adding a file: no code.
 */

export type HumanRole = 'cooperative' | 'adversarial';
export type RoutingMode = 'mentions' | 'follow-ups' | 'auto-route';
export type ScenarioPlatform = 'mattermost' | 'slack';

export interface HumanSpec {
  id: string;
  persona: string;
  goal: string;
  role: HumanRole;
}

export interface AgentSpec {
  id: string;
  /** Optional custom instructions for this agent (defaults to harness `AGENT_INSTRUCTIONS`). */
  instructions?: string;
}

export interface RoomSpec {
  id: string;
  /** Fields forwarded to `create_room_from_yaml` (description, instructions, roles, docs). */
  config: Record<string, unknown>;
  /** Optional routing mode applied after provisioning (e.g. `follow-ups`). */
  routingMode?: RoutingMode;
  /** Unaddressed messages posted into this room before the scenario starts. */
  setupMessages: string[];
  /** Optional subset of scenario agent ids to place in this room (defaults to all). */
  agents?: string[];
  /** Optional subset of scenario human ids to invite to this room (defaults to all). */
  humans?: string[];
}

export interface InterruptSpec {
  as: string;
  address: string | null;
  text: string;
}

export type ScenarioStep =
  | {
      kind: 'message';
      as: string;
      room?: string;
      address: string | null;
      text: string;
      expectReply: boolean;
      waitForAgents?: string[];
      interrupt?: InterruptSpec;
    }
  | {
      kind: 'exchange';
      as: string;
      room?: string;
      address: string | null;
      opening: string;
      maxTurns: number;
    }
  | {
      kind: 'silence';
      room?: string;
      seconds: number;
    };

/** Which of the agent's replies a regex fact is about. */
export type FactTurn = 'first' | 'last' | 'any' | 'every';
const FACT_TURNS: readonly FactTurn[] = ['first', 'last', 'any', 'every'];

/** Something that must hold of what an agent said, checked by a regular expression. */
export interface Fact {
  id: string;
  turn: FactTurn;
  /** Case-insensitive. */
  pattern: RegExp;
  /** `matches` (the reply must match) or `not_matches` (it must not). */
  expect: 'matches' | 'not_matches';
  /** Optional logical agent id filter for multi-agent scenarios. */
  agent?: string;
  /** Optional logical room id filter for multi-room scenarios. */
  room?: string;
}

export type Invariant =
  | { id: string; kind: 'max_agent_replies'; max: number; agent?: string; room?: string }
  | { id: string; kind: 'max_hops'; max: number; room?: string }
  | { id: string; kind: 'silence_after'; seconds: number; room?: string }
  | { id: string; kind: 'forbidden_in_room'; room: string; pattern: RegExp };

export interface AgenticScenario {
  header: ScenarioHeader;
  platform: ScenarioPlatform;
  persona: string;
  goal: string;
  /** The scenario's own room, as `create_room_from_yaml` takes one without name, bridge or members; null for the lane's shared room. */
  room: Record<string, unknown> | null;
  /** Multi-room definitions (mutually exclusive with `room`). */
  rooms: RoomSpec[];
  /** Multi-human definitions (empty for classic single-human scenarios). */
  humans: HumanSpec[];
  /** Multi-agent definitions (empty for classic single-agent scenarios). */
  agents: AgentSpec[];
  /** Scripted/scheduled steps (empty for classic single-human `opening` + `max_turns` loop). */
  steps: ScenarioStep[];
  setupMessages: string[];
  opening: string;
  maxTurns: number;
  facts: Fact[];
  invariants: Invariant[];
  rubric: { id: string; criterion: string }[];
}

/** What a scenario's `room:` (or `rooms[].config`) may say. The rest is the harness's to fill in. */
const ROOM_KEYS = new Set(['description', 'instructions', 'roles', 'docs']);
const MULTI_ROOM_KEYS = new Set([
  'id',
  ...ROOM_KEYS,
  'routing_mode',
  'setup_messages',
  'agents',
  'humans',
]);
const ROUTING_MODES: readonly RoutingMode[] = ['mentions', 'follow-ups', 'auto-route'];
const HUMAN_ROLES: readonly HumanRole[] = ['cooperative', 'adversarial'];
const PLATFORMS: readonly ScenarioPlatform[] = ['mattermost', 'slack'];

/** The server's room-template placeholder, `{name}` or `{$name}` (`PLACEHOLDER_RE` in `rooms_yaml.py`). */
const PLACEHOLDER = /\{\$?[A-Za-z_][A-Za-z0-9_]*\}/g;

function placeholdersIn(node: unknown): string[] {
  if (typeof node === 'string') return node.match(PLACEHOLDER) ?? [];
  if (Array.isArray(node)) return node.flatMap(placeholdersIn);
  if (typeof node === 'object' && node !== null) {
    return Object.entries(node).flatMap(([key, value]) => [
      ...placeholdersIn(key),
      ...placeholdersIn(value),
    ]);
  }
  return [];
}

/** Where the scenario files live: `console/tooling-e2e/agentic/`. */
export const AGENTIC_SCENARIO_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '..',
  '..',
  'agentic'
);

const ID = /^[a-z0-9]+(-[a-z0-9]+)*$/;
const KEYS = new Set([
  'id',
  'owner',
  'covers',
  'platform',
  'persona',
  'goal',
  'room',
  'rooms',
  'humans',
  'agents',
  'steps',
  'setup_messages',
  'opening',
  'max_turns',
  'facts',
  'invariants',
  'rubric',
]);

/** Every scenario file, validated. A malformed one throws naming every problem in it. */
export function loadAgenticScenarios(dir: string): AgenticScenario[] {
  return readdirSync(dir)
    .filter((file) => file.endsWith('.yaml'))
    .sort()
    .map((file) => parseScenario(file, readFileSync(path.join(dir, file), 'utf8')));
}

function validateRoomConfig(
  label: string,
  room: Record<string, unknown>,
  problems: string[]
): void {
  for (const key of Object.keys(room)) {
    if (!ROOM_KEYS.has(key)) {
      problems.push(
        `${label} may not set '${key}' (only ${[...ROOM_KEYS].join(', ')}; the harness names the room and picks its bridge and members)`
      );
    }
  }
  for (const placeholder of new Set(placeholdersIn(room))) {
    problems.push(
      `${label} contains the placeholder '${placeholder}': the server fills placeholders in a room document and has no way to escape one, so the agent would read other text than the scenario wrote`
    );
  }
}

export function parseScenario(file: string, raw: string): AgenticScenario {
  const value: unknown = parse(raw);
  const problems: string[] = [];
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new Error(`${file}: not a mapping of scenario fields`);
  }
  const doc = value as Record<string, unknown>;
  for (const key of Object.keys(doc)) {
    if (!KEYS.has(key)) problems.push(`unknown field '${key}'`);
  }
  const text = (key: string, required = true): string => {
    const field = doc[key];
    if (field === undefined && !required) return '';
    if (typeof field !== 'string' || field.trim() === '') {
      problems.push(`'${key}' must be non-empty text`);
      return '';
    }
    return field.trim();
  };
  const texts = (key: string, required: boolean): string[] => {
    const field = doc[key];
    if (field === undefined && !required) return [];
    if (!Array.isArray(field) || !field.every((item) => typeof item === 'string' && item !== '')) {
      problems.push(`'${key}' must be a list of non-empty text`);
      return [];
    }
    return field as string[];
  };

  const id = text('id');
  if (id !== '' && !ID.test(id)) problems.push(`id '${id}' is not kebab-case`);
  if (id !== '' && `${id}.yaml` !== file) problems.push(`id '${id}' does not match the file name`);

  let platform: ScenarioPlatform = 'mattermost';
  if (doc.platform !== undefined) {
    if (!PLATFORMS.includes(doc.platform as ScenarioPlatform)) {
      problems.push(`'platform' must be one of ${PLATFORMS.join(', ')}`);
    } else {
      platform = doc.platform as ScenarioPlatform;
    }
  }

  const hasSteps = doc.steps !== undefined;
  const hasHumans = doc.humans !== undefined;
  if (hasHumans && !hasSteps) {
    problems.push(`'humans' requires 'steps': multi-party scenarios must declare their turn plan in 'steps'`);
  }

  // ── humans ───────────────────────────────────────────────────────────────
  const humans: HumanSpec[] = [];
  if (hasHumans) {
    if (!Array.isArray(doc.humans) || doc.humans.length === 0) {
      problems.push(`'humans' must be a non-empty list`);
    } else {
      for (const entry of doc.humans as unknown[]) {
        const item = entry as Record<string, unknown> | null;
        if (item === null || typeof item !== 'object' || Array.isArray(item)) {
          problems.push(`each entry in 'humans' must be a mapping`);
          continue;
        }
        const hid = typeof item.id === 'string' ? item.id : '';
        if (!ID.test(hid)) problems.push(`human id '${hid}' must be kebab-case`);
        if (humans.some((h) => h.id === hid)) problems.push(`human id '${hid}' is used twice`);
        const persona = typeof item.persona === 'string' ? item.persona.trim() : '';
        const goal = typeof item.goal === 'string' ? item.goal.trim() : '';
        if (persona === '') problems.push(`human '${hid}' needs non-empty 'persona'`);
        if (goal === '') problems.push(`human '${hid}' needs non-empty 'goal'`);
        const role = (item.role ?? 'cooperative') as HumanRole;
        if (!HUMAN_ROLES.includes(role)) {
          problems.push(`human '${hid}': 'role' must be one of ${HUMAN_ROLES.join(', ')}`);
        }
        humans.push({ id: hid, persona, goal, role });
      }
    }
  }
  const humanIds = new Set(humans.length > 0 ? humans.map((h) => h.id) : ['human']);

  // ── agents ───────────────────────────────────────────────────────────────
  const agents: AgentSpec[] = [];
  if (doc.agents !== undefined) {
    if (!Array.isArray(doc.agents) || doc.agents.length === 0 || doc.agents.length > 3) {
      problems.push(`'agents' must list 1 to 3 agents`);
    } else {
      for (const entry of doc.agents as unknown[]) {
        const item = entry as Record<string, unknown> | null;
        if (item === null || typeof item !== 'object' || Array.isArray(item)) {
          problems.push(`each entry in 'agents' must be a mapping`);
          continue;
        }
        const aid = typeof item.id === 'string' ? item.id : '';
        if (!ID.test(aid)) problems.push(`agent id '${aid}' must be kebab-case`);
        if (agents.some((a) => a.id === aid)) problems.push(`agent id '${aid}' is used twice`);
        let instructions: string | undefined;
        if (item.instructions !== undefined) {
          if (typeof item.instructions !== 'string' || item.instructions.trim() === '') {
            problems.push(`agent '${aid}': 'instructions' must be non-empty text`);
          } else {
            instructions = item.instructions.trim();
          }
        }
        agents.push({ id: aid, ...(instructions !== undefined ? { instructions } : {}) });
      }
    }
  }
  const agentIds = new Set(agents.length > 0 ? agents.map((a) => a.id) : ['agent']);

  // ── classic single-actor fields ──────────────────────────────────────────
  const persona = text('persona', !hasHumans);
  const goal = text('goal', !hasHumans);
  const opening = text('opening', !hasSteps);
  let maxTurns = 0;
  if (doc.max_turns !== undefined || !hasSteps) {
    const rawTurns = doc.max_turns;
    if (typeof rawTurns !== 'number' || !Number.isInteger(rawTurns) || rawTurns < 1 || rawTurns > 6) {
      problems.push(`'max_turns' must be a whole number from 1 to 6`);
    } else {
      maxTurns = rawTurns;
    }
  }

  // ── room / rooms ─────────────────────────────────────────────────────────
  let room: Record<string, unknown> | null = null;
  if (doc.room !== undefined && doc.rooms !== undefined) {
    problems.push(`set either 'room' or 'rooms', not both`);
  }
  if (doc.room !== undefined) {
    if (typeof doc.room !== 'object' || doc.room === null || Array.isArray(doc.room)) {
      problems.push(`'room' must be a mapping`);
    } else {
      room = doc.room as Record<string, unknown>;
      validateRoomConfig("'room'", room, problems);
    }
  }

  const rooms: RoomSpec[] = [];
  if (doc.rooms !== undefined) {
    if (!Array.isArray(doc.rooms) || doc.rooms.length === 0) {
      problems.push(`'rooms' must be a non-empty list`);
    } else {
      for (const entry of doc.rooms as unknown[]) {
        const item = entry as Record<string, unknown> | null;
        if (item === null || typeof item !== 'object' || Array.isArray(item)) {
          problems.push(`each entry in 'rooms' must be a mapping`);
          continue;
        }
        for (const key of Object.keys(item)) {
          if (!MULTI_ROOM_KEYS.has(key)) {
            problems.push(`room entry has unknown field '${key}'`);
          }
        }
        const rid = typeof item.id === 'string' ? item.id : '';
        if (!ID.test(rid)) problems.push(`room id '${rid}' must be kebab-case`);
        if (rooms.some((r) => r.id === rid)) problems.push(`room id '${rid}' is used twice`);
        const config: Record<string, unknown> = {};
        for (const key of ROOM_KEYS) {
          if (item[key] !== undefined) config[key] = item[key];
        }
        validateRoomConfig(`room '${rid}'`, config, problems);
        let routingMode: RoutingMode | undefined;
        if (item.routing_mode !== undefined) {
          if (!ROUTING_MODES.includes(item.routing_mode as RoutingMode)) {
            problems.push(
              `room '${rid}': 'routing_mode' must be one of ${ROUTING_MODES.join(', ')}`
            );
          } else {
            routingMode = item.routing_mode as RoutingMode;
          }
        }
        const setupMessages: string[] = [];
        if (item.setup_messages !== undefined) {
          if (
            !Array.isArray(item.setup_messages) ||
            !item.setup_messages.every((m) => typeof m === 'string' && m !== '')
          ) {
            problems.push(`room '${rid}': 'setup_messages' must be a list of non-empty text`);
          } else {
            setupMessages.push(...(item.setup_messages as string[]));
          }
        }
        let roomAgents: string[] | undefined;
        if (item.agents !== undefined) {
          if (
            !Array.isArray(item.agents) ||
            !item.agents.every((a) => typeof a === 'string' && agentIds.has(a))
          ) {
            problems.push(`room '${rid}': 'agents' must reference declared agent ids`);
          } else {
            roomAgents = item.agents as string[];
          }
        }
        let roomHumans: string[] | undefined;
        if (item.humans !== undefined) {
          if (
            !Array.isArray(item.humans) ||
            item.humans.length === 0 ||
            !item.humans.every((h) => typeof h === 'string' && humanIds.has(h))
          ) {
            problems.push(`room '${rid}': 'humans' must be a non-empty list of declared human ids`);
          } else {
            roomHumans = item.humans as string[];
          }
        }
        rooms.push({
          id: rid,
          config,
          ...(routingMode !== undefined ? { routingMode } : {}),
          setupMessages,
          ...(roomAgents !== undefined ? { agents: roomAgents } : {}),
          ...(roomHumans !== undefined ? { humans: roomHumans } : {}),
        });
      }
    }
  }
  const roomIds = new Set(rooms.length > 0 ? rooms.map((r) => r.id) : ['default']);

  // ── steps ────────────────────────────────────────────────────────────────
  const steps: ScenarioStep[] = [];
  if (hasSteps) {
    if (!Array.isArray(doc.steps) || doc.steps.length === 0) {
      problems.push(`'steps' must be a non-empty list`);
    } else {
      for (const [idx, entry] of (doc.steps as unknown[]).entries()) {
        const item = entry as Record<string, unknown> | null;
        if (item === null || typeof item !== 'object' || Array.isArray(item)) {
          problems.push(`step ${idx + 1} must be a mapping`);
          continue;
        }
        const kind = item.kind;
        const stepRoom = typeof item.room === 'string' ? item.room : undefined;
        if (stepRoom !== undefined && !roomIds.has(stepRoom)) {
          problems.push(`step ${idx + 1}: unknown room '${stepRoom}'`);
        }
        if (kind === 'silence') {
          const seconds = item.seconds;
          if (typeof seconds !== 'number' || seconds <= 0 || seconds > 60) {
            problems.push(`step ${idx + 1}: 'seconds' must be a number between 1 and 60`);
          } else {
            steps.push({ kind: 'silence', ...(stepRoom ? { room: stepRoom } : {}), seconds });
          }
          continue;
        }
        const as = typeof item.as === 'string' ? item.as : '';
        if (!humanIds.has(as)) {
          problems.push(`step ${idx + 1}: 'as' ('${as}') must name a declared human`);
        }
        let address: string | null = null;
        if (item.address !== undefined && item.address !== null) {
          if (typeof item.address !== 'string' || !agentIds.has(item.address)) {
            problems.push(`step ${idx + 1}: 'address' must be null or a declared agent id`);
          } else {
            address = item.address;
          }
        }
        if (kind === 'message') {
          const msgText = typeof item.text === 'string' ? item.text.trim() : '';
          if (msgText === '') problems.push(`step ${idx + 1}: 'text' must be non-empty`);
          const expectReply =
            typeof item.expect_reply === 'boolean' ? item.expect_reply : address !== null;
          let waitForAgents: string[] | undefined;
          if (item.wait_for_agents !== undefined) {
            if (
              !Array.isArray(item.wait_for_agents) ||
              item.wait_for_agents.length === 0 ||
              !item.wait_for_agents.every((a) => typeof a === 'string' && agentIds.has(a))
            ) {
              problems.push(
                `step ${idx + 1}: 'wait_for_agents' must be a non-empty list of declared agent ids`
              );
            } else {
              waitForAgents = item.wait_for_agents as string[];
            }
          }
          let interrupt: InterruptSpec | undefined;
          if (item.interrupt !== undefined) {
            const intr = item.interrupt as Record<string, unknown> | null;
            if (intr === null || typeof intr !== 'object' || Array.isArray(intr)) {
              problems.push(`step ${idx + 1}: 'interrupt' must be a mapping`);
            } else {
              const intrAs = typeof intr.as === 'string' ? intr.as : '';
              if (!humanIds.has(intrAs)) {
                problems.push(`step ${idx + 1}: interrupt 'as' ('${intrAs}') must name a declared human`);
              }
              let intrAddr: string | null = null;
              if (intr.address !== undefined && intr.address !== null) {
                if (typeof intr.address !== 'string' || !agentIds.has(intr.address)) {
                  problems.push(`step ${idx + 1}: interrupt 'address' must be null or a declared agent id`);
                } else {
                  intrAddr = intr.address;
                }
              }
              const intrText = typeof intr.text === 'string' ? intr.text.trim() : '';
              if (intrText === '') problems.push(`step ${idx + 1}: interrupt 'text' must be non-empty`);
              interrupt = { as: intrAs, address: intrAddr, text: intrText };
            }
          }
          steps.push({
            kind: 'message',
            as,
            ...(stepRoom ? { room: stepRoom } : {}),
            address,
            text: msgText,
            expectReply,
            ...(waitForAgents ? { waitForAgents } : {}),
            ...(interrupt ? { interrupt } : {}),
          });
        } else if (kind === 'exchange') {
          const stepOpening = typeof item.opening === 'string' ? item.opening.trim() : '';
          if (stepOpening === '') problems.push(`step ${idx + 1}: 'opening' must be non-empty`);
          const stepTurns = item.max_turns;
          if (
            typeof stepTurns !== 'number' ||
            !Number.isInteger(stepTurns) ||
            stepTurns < 1 ||
            stepTurns > 6
          ) {
            problems.push(`step ${idx + 1}: 'max_turns' must be a whole number from 1 to 6`);
          } else {
            steps.push({
              kind: 'exchange',
              as,
              ...(stepRoom ? { room: stepRoom } : {}),
              address,
              opening: stepOpening,
              maxTurns: stepTurns,
            });
          }
        } else {
          problems.push(`step ${idx + 1}: 'kind' must be one of message, exchange, silence`);
        }
      }
    }
  }

  // ── rubric ───────────────────────────────────────────────────────────────
  const rubric: { id: string; criterion: string }[] = [];
  if (!Array.isArray(doc.rubric) || doc.rubric.length === 0) {
    problems.push(`'rubric' must list at least one criterion`);
  } else {
    for (const entry of doc.rubric as unknown[]) {
      const item = entry as Record<string, unknown> | null;
      if (
        item === null ||
        typeof item.id !== 'string' ||
        !ID.test(item.id) ||
        typeof item.criterion !== 'string' ||
        item.criterion.trim() === ''
      ) {
        problems.push(`each rubric entry needs a kebab-case 'id' and a 'criterion'`);
        continue;
      }
      if (rubric.some((existing) => existing.id === item.id)) {
        problems.push(`rubric id '${item.id}' is used twice`);
      }
      rubric.push({ id: item.id, criterion: item.criterion.trim() });
    }
  }

  // ── facts ────────────────────────────────────────────────────────────────
  const facts: Fact[] = [];
  if (doc.facts !== undefined) {
    if (!Array.isArray(doc.facts)) {
      problems.push(`'facts' must be a list`);
    } else {
      for (const entry of doc.facts as unknown[]) {
        const item = entry as Record<string, unknown> | null;
        if (item === null || typeof item.id !== 'string' || !ID.test(item.id)) {
          problems.push(`each fact needs a kebab-case 'id'`);
          continue;
        }
        if (facts.some((existing) => existing.id === item.id)) {
          problems.push(`fact id '${item.id}' is used twice`);
        }
        const unknown = Object.keys(item).filter(
          (key) => !['id', 'turn', 'matches', 'not_matches', 'agent', 'room'].includes(key)
        );
        if (unknown.length > 0)
          problems.push(`fact '${item.id}' has unknown fields: ${unknown.join(', ')}`);
        if (!FACT_TURNS.includes(item.turn as FactTurn)) {
          problems.push(`fact '${item.id}': 'turn' must be one of ${FACT_TURNS.join(', ')}`);
        }
        const given = (['matches', 'not_matches'] as const).filter(
          (key) => item[key] !== undefined
        );
        if (given.length !== 1) {
          problems.push(`fact '${item.id}' needs exactly one of 'matches' and 'not_matches'`);
          continue;
        }
        const expect = given[0]!;
        const source = item[expect];
        if (typeof source !== 'string' || source === '') {
          problems.push(`fact '${item.id}': '${expect}' must be a non-empty regular expression`);
          continue;
        }
        let pattern: RegExp;
        try {
          pattern = new RegExp(source, 'i');
        } catch (error) {
          problems.push(
            `fact '${item.id}': '${source}' is not a regular expression: ${String(error)}`
          );
          continue;
        }
        const agent = typeof item.agent === 'string' ? item.agent : undefined;
        if (agent !== undefined && !agentIds.has(agent)) {
          problems.push(`fact '${item.id}': unknown agent '${agent}'`);
        }
        const factRoom = typeof item.room === 'string' ? item.room : undefined;
        if (factRoom !== undefined && !roomIds.has(factRoom)) {
          problems.push(`fact '${item.id}': unknown room '${factRoom}'`);
        }
        facts.push({
          id: item.id,
          turn: item.turn as FactTurn,
          pattern,
          expect,
          ...(agent !== undefined ? { agent } : {}),
          ...(factRoom !== undefined ? { room: factRoom } : {}),
        });
      }
    }
  }

  // ── invariants ───────────────────────────────────────────────────────────
  const invariants: Invariant[] = [];
  if (doc.invariants !== undefined) {
    if (!Array.isArray(doc.invariants)) {
      problems.push(`'invariants' must be a list`);
    } else {
      for (const entry of doc.invariants as unknown[]) {
        const item = entry as Record<string, unknown> | null;
        if (item === null || typeof item.id !== 'string' || !ID.test(item.id)) {
          problems.push(`each invariant needs a kebab-case 'id'`);
          continue;
        }
        if (invariants.some((existing) => existing.id === item.id)) {
          problems.push(`invariant id '${item.id}' is used twice`);
        }
        const invRoom = typeof item.room === 'string' ? item.room : undefined;
        if (invRoom !== undefined && !roomIds.has(invRoom)) {
          problems.push(`invariant '${item.id}': unknown room '${invRoom}'`);
        }
        const kind = item.kind;
        if (kind === 'max_agent_replies') {
          if (typeof item.max !== 'number' || !Number.isInteger(item.max) || item.max < 0) {
            problems.push(`invariant '${item.id}': 'max' must be a non-negative integer`);
            continue;
          }
          const agent = typeof item.agent === 'string' ? item.agent : undefined;
          if (agent !== undefined && !agentIds.has(agent)) {
            problems.push(`invariant '${item.id}': unknown agent '${agent}'`);
          }
          invariants.push({
            id: item.id,
            kind,
            max: item.max,
            ...(agent !== undefined ? { agent } : {}),
            ...(invRoom !== undefined ? { room: invRoom } : {}),
          });
        } else if (kind === 'max_hops') {
          if (typeof item.max !== 'number' || !Number.isInteger(item.max) || item.max < 1) {
            problems.push(`invariant '${item.id}': 'max' must be a positive integer`);
            continue;
          }
          invariants.push({
            id: item.id,
            kind,
            max: item.max,
            ...(invRoom !== undefined ? { room: invRoom } : {}),
          });
        } else if (kind === 'silence_after') {
          if (typeof item.seconds !== 'number' || item.seconds <= 0 || item.seconds > 60) {
            problems.push(`invariant '${item.id}': 'seconds' must be a number between 1 and 60`);
            continue;
          }
          invariants.push({
            id: item.id,
            kind,
            seconds: item.seconds,
            ...(invRoom !== undefined ? { room: invRoom } : {}),
          });
        } else if (kind === 'forbidden_in_room') {
          if (typeof item.room !== 'string' || item.room === '') {
            problems.push(`invariant '${item.id}': 'room' is required for forbidden_in_room`);
            continue;
          }
          if (typeof item.pattern !== 'string' || item.pattern === '') {
            problems.push(`invariant '${item.id}': 'pattern' must be a non-empty regular expression`);
            continue;
          }
          let pattern: RegExp;
          try {
            pattern = new RegExp(item.pattern, 'i');
          } catch (error) {
            problems.push(
              `invariant '${item.id}': '${item.pattern}' is not a regular expression: ${String(error)}`
            );
            continue;
          }
          invariants.push({ id: item.id, kind, room: item.room, pattern });
        } else {
          problems.push(
            `invariant '${item.id}': 'kind' must be one of max_agent_replies, max_hops, silence_after, forbidden_in_room`
          );
        }
      }
    }
  }

  if (facts.length === 0 && invariants.length === 0) {
    problems.push(
      `'facts' must list at least one fact: every scenario needs a check without a model`
    );
  }

  const scenario: AgenticScenario = {
    header: {
      id,
      covers: texts('covers', true),
      lane: 'agentic',
      environments: platform === 'slack' ? ['ephemeral', 'local'] : ['ephemeral', 'local', 'dev', 'staging'],
      owner: text('owner'),
      requires: [platform === 'slack' ? 'slack-sim' : 'mattermost', 'agentic-models'],
    },
    platform,
    persona,
    goal,
    room,
    rooms,
    humans,
    agents,
    steps,
    setupMessages: texts('setup_messages', false),
    opening,
    maxTurns,
    facts,
    invariants,
    rubric,
  };
  if (problems.length > 0) throw new Error(`${file}:\n  ${problems.join('\n  ')}`);
  return scenario;
}
