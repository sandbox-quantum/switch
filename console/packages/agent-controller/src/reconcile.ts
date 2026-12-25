import { totalmem } from 'node:os';
import { isAbsolute } from 'node:path';
import {
  isSafeId,
  machineCap,
  providerAgentEnvironment,
  providerLoginEnvironment,
  providerUnsupportedReason,
  runtimeModeFor,
  type SharedHostConfig,
} from '@switch-console/agent-providers';
import type { AgentRemovalDeps, LeftoverWatch } from './box/agent-removal';
import {
  isConfigProblemDetail,
  NEWER_CONFIG_DETAIL,
  NEWER_CONFIG_DETAIL_CLOUD,
  UNOBSERVABLE_DETAIL,
} from './config-problems';
import {
  type DefinitionContext,
  effectiveDefinition,
  howToAllow,
  unallowedDirectory,
} from './device-policy';
import { LaunchOutcomeUnknown, ReasonedError } from './errors';
import { localAppMcpSignature, type LocalAppMcpServers } from './local-apps-mcp';
import { errorCode, errorMessage, type Logger } from './log';
import { MODEL_LOGIN_FIELD } from './model-logins';
import { expandHome, insideDataDir } from './paths';
import {
  type AgentObservation,
  type AgentRuntime,
  emptyObservation,
  MAX_CONFIG_BYTES,
} from './runtime';
import {
  type AgentAssignment,
  type AgentDefinition,
  type Assignment,
  isProvider,
  type Provider,
  type ReasonCode,
} from './schemas';
import type { GivenLogin } from './sealed-logins';
import type { PieceStore, SkillDelivery } from './skill-delivery';
import { syncDefinitionSkills } from './skills';
import { isCredentialFailure, LAUNCH_GRACE_MS, noSessionMidTurn } from './status';
import type { AgentRow, ControllerStore } from './store';
import {
  advancedConfigDefinitionProblem,
  buildWatcherTemplate,
  definitionInRoom,
  launchPermissionMode,
} from './template';

export type StartAction = {
  kind: 'start';
  agentId: string;
  entry: AgentAssignment;
  restart: boolean;
  replaceIdentity: boolean;
  clearTakenOver: boolean;
  /** Counted in `restarts_10m`: anything but the first start of an agent here. */
  relaunch: boolean;
  why: string;
  /** Box mode: false for a restart nobody in its rooms asked for, so a cut-off turn owes its line. */
  asked?: boolean;
  /**
   * Only to bring its skills in line, on a host already running what it was
   * given: a launch that fails is tried again with backoff, never recorded
   * as the agent failing.
   */
  skillsRetry?: true;
};

export type Action =
  | StartAction
  /** `write` is false when nothing is running and the agent host is already off: only the record moves. */
  | { kind: 'stop'; agentId: string; revision: number; write: boolean }
  | { kind: 'remove'; agentId: string }
  | {
      kind: 'invalid';
      agentId: string;
      revision: number;
      reason: 'definition_invalid' | 'not_allowed_on_device';
      detail: string;
      stop: boolean;
    }
  /** Its saved config is a newer controller's (`configProblem: 'newer'`): left as it is, and said. */
  | { kind: 'unreadable'; agentId: string; revision: number; detail: string }
  /** Its saved config reads again: the failure that said it couldn't goes. */
  | { kind: 'readable'; agentId: string }
  /** Outside box mode: not started, because this machine already runs as many agent hosts as it has room for. */
  | { kind: 'over_capacity'; agentId: string; revision: number; detail: string }
  | {
      kind: 'hold';
      agentId: string;
      why: string;
      /** Held for a restart owed for new credentials: said once per debt, not every pass. */
      owedCredentials?: true;
    };

/** How long a config too large to write waits before it is built again. */
export const CONFIG_TOO_LARGE_RETRY_MS = 5 * 60_000;

export {
  NEWER_CONFIG_DETAIL,
  NEWER_CONFIG_DETAIL_CLOUD,
  UNOBSERVABLE_DETAIL,
} from './config-problems';

/** Box mode: how long a restart for new credentials waits for a session's turn to end before it goes ahead anyway. */
export const CREDENTIAL_RESTART_WAIT_MS = 10 * 60 * 1000;

/**
 * Box mode: the agents owed a restart because their relay credentials (or the login
 * in them) were rewritten while their host ran busy. `ensureCredentials`
 * says a file was rewritten only on the pass that rewrites it, so the debt is
 * kept here until a start pays it. In memory only: a controller that restarts
 * starts every host afresh, on the credentials as written.
 */
export class CredentialRestarts {
  private readonly since = new Map<string, number>();
  private readonly held = new Set<string>();

  owe(agentId: string, nowMs: number): void {
    if (!this.since.has(agentId)) this.since.set(agentId, nowMs);
  }

  settle(agentId: string): void {
    this.since.delete(agentId);
    this.held.delete(agentId);
  }

  /** True the first time the agent's restart is held for this debt: the hold is logged once, not every pass. */
  firstHold(agentId: string): boolean {
    if (this.held.has(agentId)) return false;
    this.held.add(agentId);
    return true;
  }

  owed(): Map<string, number> {
    return new Map(this.since);
  }
}

/**
 * Why an assigned agent cannot be applied on this machine as defined, or null
 * when it can. No agent may work in the controller's data directory (a link
 * to it is found only when the agent starts), and one may work outside the
 * workspaces folder only where the device allows it. In box mode only the
 * providers the box offers (`context.offered`) are run.
 */
export function definitionProblem(
  entry: AgentAssignment,
  context: DefinitionContext
): string | null {
  return definitionRefusal(entry, context)?.detail ?? null;
}

/**
 * `definitionProblem` with the reason a status report gives for it:
 * `not_allowed_on_device` for a folder the device has not allowed the agent
 * yet, which its owner can allow, and `definition_invalid` for the rest.
 */
export function definitionRefusal(
  entry: AgentAssignment,
  context: DefinitionContext
): { reason: 'definition_invalid' | 'not_allowed_on_device'; detail: string } | null {
  const detail = invalidDefinition(entry, context);
  if (detail !== null) return { reason: 'definition_invalid', detail };
  const unallowed = unallowedDirectory(entry, context);
  if (unallowed === null) return null;
  return {
    reason: 'not_allowed_on_device',
    detail: `Switch asks for this agent to work in ${unallowed}, outside ${context.workspaces}, and this device has not allowed that. ${howToAllow(entry.agent_id, { directory: unallowed }, context.dataDir)}`,
  };
}

function invalidDefinition(entry: AgentAssignment, context: DefinitionContext): string | null {
  if (!isSafeId(entry.agent_id))
    return `The agent id '${entry.agent_id}' cannot be used as a directory name.`;
  if (
    !isProvider(entry.definition.provider) ||
    (context.offered !== undefined && !context.offered.includes(entry.definition.provider))
  )
    return `This controller does not run the provider '${entry.definition.provider}'.`;
  const advancedProblem = advancedConfigDefinitionProblem(
    entry.definition.provider,
    entry.definition
  );
  if (advancedProblem) return advancedProblem;
  for (const [roomId, room] of Object.entries(entry.definition.room_settings ?? {})) {
    const problem = advancedConfigDefinitionProblem(
      entry.definition.provider,
      definitionInRoom(entry.definition, room)
    );
    if (problem) return `In room ${roomId}: ${problem}`;
  }
  if (entry.definition.isolation === 'unknown')
    return 'This controller does not know the isolation this agent asks for.';
  if (entry.definition.directory === null && !isSafeId(entry.definition.name))
    return `The agent name '${entry.definition.name}' cannot be used as a workspace directory name; set a directory.`;
  if (entry.definition.directory !== null) {
    const directory = expandHome(entry.definition.directory);
    if (!isAbsolute(directory))
      return `The working directory '${entry.definition.directory}' is not an absolute path.`;
    if (insideDataDir(context.dataDir, directory))
      return `The working directory ${directory} is inside this controller's data directory ${context.dataDir}, which holds its credentials. Choose another directory.`;
  }
  return null;
}

/**
 * Whether an agent host was last configured as this device allows `entry`
 * now: the runtime mode it was given (unknown in a configuration written
 * without one) and the permission mode its agent definition names.
 */
function devicePolicyApplied(
  configured: NonNullable<AgentObservation['configured']>,
  entry: AgentAssignment,
  context: DefinitionContext
): boolean {
  const definition = effectiveDefinition(entry, context);
  const runtimeMode = runtimeModeFor({
    autoApprove: definition.auto_approve,
    autoMode: definition.auto_mode,
  });
  if (configured.runtimeMode !== null && configured.runtimeMode !== runtimeMode) return false;
  if (!isProvider(definition.provider)) return true;
  return configured.permissionMode === launchPermissionMode(definition.provider, definition);
}

/**
 * Decides what to do for each agent, from the assignment, what was applied,
 * and what is running. Pure: it reads nothing and changes nothing.
 *
 * Running agents are started when never applied. When their revision moved,
 * the new definition is written to the running agent host, which brings its
 * live sessions in step as each finishes its turn; the agent host is
 * restarted only when the provider or working directory changed, since those
 * cannot carry over to its sessions. They are started again when
 * their agent host is gone without a recorded failure (a reboot, say) once the
 * launch grace has passed, so an agent host still coming up is not launched
 * twice. A running agent host whose relay credentials were just rewritten (the
 * relay came back on another port) is restarted, since it reads them only
 * when it starts. An agent host that failed, or stood down because another client
 * took its connection, stays down until a new revision or an explicit
 * restart; one that failed on its relay token is relaunched only when the
 * credentials were rewritten since. A revision older than the one applied is
 * refused.
 */
export function planReconcile(input: {
  assignment: Assignment;
  /** What definitions are checked against here (`definitionProblem`). */
  context: DefinitionContext;
  rows: AgentRow[];
  observations: Map<string, AgentObservation>;
  /** Agents whose relay credentials file was rewritten in this pass. */
  credentialsChanged: Set<string>;
  /**
   * The local-app MCP servers' current signature per agent (`localAppMcpSignature`
   * of what a start would attach now), for agents whose host is alive. A live
   * host reads its servers only when it starts, so a changed signature (the
   * broker came back on other ports or tokens) restarts it at the same revision.
   */
  localMcpSignatures?: ReadonlyMap<string, string>;
  nowMs: number;
  /** Box mode (`ControllerDeps.box`). */
  box?: boolean;
  /**
   * Agents whose last config lacks a skill they should have, or whose store
   * couldn't be asked (`SkillDelivery`), whose next try is due: started
   * again, not restarted, to fetch it.
   */
  skillsRetryDue?: Set<string>;
  /**
   * Agents whose agent host is stopped on purpose until their next message
   * (resting until their next message; `AgentRest`). Not started for
   * being down, nor restarted for new credentials, which their next start
   * reads; a new revision still starts them.
   */
  suspended?: Set<string>;
  /**
   * When each agent first became owed a restart for new credentials
   * (`CredentialRestarts`): one whose session is mid-turn waits for the
   * turn, up to `CREDENTIAL_RESTART_WAIT_MS` from then.
   */
  credentialsOwedSince?: Map<string, number>;
  /**
   * Outside box mode: the most agent hosts this machine runs at once. A start
   * past it is held back as `over_capacity`, in assignment order, until one
   * stops. Absent, no limit.
   */
  maxAgentHosts?: number;
}): Action[] {
  const actions: Action[] = [];
  const rows = new Map(input.rows.map((row) => [row.agentId, row]));
  const assigned = new Set<string>();
  for (const entry of input.assignment.agents) {
    const agentId = entry.agent_id;
    assigned.add(agentId);
    const row = rows.get(agentId) ?? null;
    const observation = input.observations.get(agentId);
    if (!observation) throw new Error(`No observation of agent ${agentId} to reconcile against.`);
    const applied = row?.appliedRevision ?? null;
    const problem = definitionRefusal(entry, input.context);
    if (problem) {
      if (
        row?.failure?.revision !== entry.revision ||
        row.failure.reason !== problem.reason ||
        observation.alive
      )
        actions.push({
          kind: 'invalid',
          agentId,
          revision: entry.revision,
          reason: problem.reason,
          detail: problem.detail,
          stop: observation.alive,
        });
      continue;
    }
    if (applied !== null && applied > entry.revision) {
      actions.push({
        kind: 'hold',
        agentId,
        why: `revision ${entry.revision} is older than the applied revision ${applied}`,
      });
      continue;
    }
    if (entry.desired_state === 'unknown') {
      actions.push({
        kind: 'hold',
        agentId,
        why: 'the desired state is not one this controller knows',
      });
      continue;
    }
    if (entry.desired_state === 'stopped') {
      // Its files can't be read: nothing says it is off, so it is stopped
      // for real, and recorded only once that went through.
      if (observation.configProblem === 'unobservable') {
        actions.push({ kind: 'stop', agentId, revision: entry.revision, write: true });
        continue;
      }
      const off = observation.flags === null || observation.flags.enabled === false;
      if (observation.alive || !off) {
        if (observation.flags?.enabled !== false || applied !== entry.revision)
          actions.push({ kind: 'stop', agentId, revision: entry.revision, write: true });
      } else if (applied !== entry.revision)
        actions.push({ kind: 'stop', agentId, revision: entry.revision, write: false });
      continue;
    }
    if (observation.configProblem === 'newer' || observation.configProblem === 'unobservable') {
      // Nothing is written over what this controller can't read: a newer
      // one's, after a downgrade, or files it can't open. Only this agent
      // waits; said once per revision. Stopping it (above) needs no config.
      const detail =
        observation.configProblem !== 'newer'
          ? UNOBSERVABLE_DETAIL
          : input.box
            ? NEWER_CONFIG_DETAIL_CLOUD
            : NEWER_CONFIG_DETAIL;
      if (row?.failure?.revision !== entry.revision || row.failure.detail !== detail)
        actions.push({ kind: 'unreadable', agentId, revision: entry.revision, detail });
      continue;
    }
    if (observation.configProblem === 'damaged') {
      // Not JSON at all: nothing in it to keep, so it is written afresh.
      actions.push({
        kind: 'start',
        agentId,
        entry,
        relaunch: true,
        restart: observation.alive,
        replaceIdentity: true,
        clearTakenOver: false,
        why: 'its saved config is damaged; writing it afresh',
      });
      continue;
    }
    if (isConfigProblemDetail(row?.failure?.detail)) {
      // An observe that didn't answer (a split box's launcher, slow) says
      // nothing about the config: the last known problem stands.
      if (observation.unobserved) continue;
      // Readable again (Switch was updated): the failure no longer holds.
      actions.push({ kind: 'readable', agentId });
    }
    const suspended = input.suspended?.has(agentId) ?? false;
    if (suspended && applied !== null && applied >= entry.revision) continue;
    const credentialsChanged = input.credentialsChanged.has(agentId);
    const base = {
      kind: 'start' as const,
      agentId,
      entry,
      relaunch: applied !== null || observation.configured !== null,
    };
    if (applied === null || applied < entry.revision) {
      // A config too large to write was tried at this revision moments ago,
      // its host running on its last settings: building it again gives the
      // same, so it waits.
      // A host that died starts again on the next pass, on its last settings.
      if (
        observation.alive &&
        row?.failure?.reason === 'config_too_large' &&
        row.failure.revision === entry.revision &&
        input.nowMs - Date.parse(row.changedAt) < CONFIG_TOO_LARGE_RETRY_MS
      )
        continue;
      // The working directory is resolved when starting, and compared there too.
      const replaceIdentity =
        observation.configured !== null &&
        observation.configured.provider !== entry.definition.provider;
      actions.push({
        ...base,
        restart: replaceIdentity || (observation.alive && observation.flags?.enabled === false),
        replaceIdentity,
        clearTakenOver: true,
        why:
          (applied === null ? 'not applied yet' : `revision ${applied} → ${entry.revision}`) +
          (suspended ? ' (its host was stopped until its next message)' : ''),
      });
      continue;
    }
    if (observation.alive) {
      const desiredMcpSignature = input.localMcpSignatures?.get(agentId);
      if (observation.flags?.enabled === false)
        actions.push({
          ...base,
          restart: true,
          replaceIdentity: false,
          clearTakenOver: false,
          why: 'its agent host is being turned off',
        });
      else if (credentialsChanged) {
        // A login given or changed while a reply is being written would cut
        // it off with no line to the room: wait for the turn to end,
        // as a self-update does, but not for ever.
        // Only a login change waits (`credentialsOwedSince` holds those): the
        // relay keeps the host's token then, so the running turn can finish.
        // A new endpoint or token has already cut the old host off.
        const owedSince = input.credentialsOwedSince?.get(agentId);
        if (
          owedSince !== undefined &&
          !noSessionMidTurn([observation]) &&
          input.nowMs - owedSince < CREDENTIAL_RESTART_WAIT_MS
        )
          actions.push({
            kind: 'hold',
            agentId,
            why: 'a session is mid-turn; it restarts for its new relay endpoint or token once the turn ends',
            owedCredentials: true,
          });
        else
          actions.push({
            ...base,
            restart: true,
            replaceIdentity: false,
            clearTakenOver: false,
            // Nobody in its rooms asked for it (box mode): a turn it cuts off owes its line.
            ...(input.box ? { asked: false } : {}),
            why:
              owedSince !== undefined && input.nowMs - owedSince >= CREDENTIAL_RESTART_WAIT_MS
                ? 'its relay endpoint or token changed; a session was still mid-turn after the wait'
                : 'its relay endpoint or token changed',
          });
      } else if (observation.configProblem === 'too_large')
        // Written before skills moved out of its config: rewritten, keeping
        // its identity, without stopping it.
        actions.push({
          ...base,
          restart: false,
          replaceIdentity: false,
          clearTakenOver: false,
          why: 'its config is too large to read; rewriting it without skills inline',
        });
      else if (
        desiredMcpSignature !== undefined &&
        observation.configured !== null &&
        observation.configured.localMcpSignature !== desiredMcpSignature
      ) {
        // Wait for an active turn to finish: a local-app connect/disconnect or
        // policy change also refreshes discovery while keeping the previous
        // bundle open, so restarting mid-turn would cut off an in-flight reply.
        if (!noSessionMidTurn([observation]))
          actions.push({
            kind: 'hold',
            agentId,
            why: 'a session is mid-turn; it restarts for its local tool broker endpoints once the turn ends',
          });
        else
          actions.push({
            ...base,
            restart: true,
            replaceIdentity: false,
            clearTakenOver: false,
            why: 'its local tool broker endpoints changed',
          });
      } else if (input.skillsRetryDue?.has(agentId))
        actions.push({
          ...base,
          restart: false,
          replaceIdentity: false,
          clearTakenOver: false,
          why: 'its skills are due another try',
          skillsRetry: true,
        });
      else if (
        observation.configured !== null &&
        !devicePolicyApplied(observation.configured, entry, input.context)
      )
        actions.push({
          ...base,
          restart: false,
          replaceIdentity: false,
          clearTakenOver: false,
          why: 'what this device allows it changed',
        });
      continue;
    }
    if (observation.takenOver) continue;
    if (observation.failure) {
      if (isCredentialFailure(observation.failure) && credentialsChanged)
        actions.push({
          ...base,
          restart: false,
          replaceIdentity: false,
          clearTakenOver: false,
          why: 'its relay token was refused, and it has a new one',
        });
      continue;
    }
    // Launched moments ago: the agent host writes the records that show it alive
    // only once it is up, and launching again now would race the first.
    if (row && input.nowMs - Date.parse(row.changedAt) < LAUNCH_GRACE_MS) continue;
    actions.push({
      ...base,
      restart: false,
      replaceIdentity: false,
      clearTakenOver: false,
      why: 'its agent host is not running',
    });
  }
  for (const row of input.rows)
    if (!assigned.has(row.agentId)) actions.push({ kind: 'remove', agentId: row.agentId });
  return input.maxAgentHosts === undefined
    ? actions
    : withinHostCap(actions, input.assignment, input.observations, input.maxAgentHosts);
}

/**
 * Holds back the starts that would run more agent hosts than `max`: the
 * hosts running now count first, then each start of one that is not, in
 * assignment order. Restarting a running host adds none.
 */
function withinHostCap(
  actions: Action[],
  assignment: Assignment,
  observations: Map<string, AgentObservation>,
  max: number
): Action[] {
  const running = assignment.agents.filter(
    (entry) => observations.get(entry.agent_id)?.alive === true
  ).length;
  const starts = actions.filter(
    (action): action is StartAction =>
      action.kind === 'start' && observations.get(action.agentId)?.alive !== true
  );
  const wanted = running + starts.length;
  if (wanted <= max) return actions;
  const held = new Set(starts.slice(Math.max(0, max - running)));
  const detail = `This machine runs at most ${max} agent hosts (SWITCH_MAX_AGENT_HOSTS sets it), and ${wanted} are assigned to run here. This one starts once another stops.`;
  return actions.map((action) =>
    action.kind === 'start' && held.has(action)
      ? {
          kind: 'over_capacity' as const,
          agentId: action.agentId,
          revision: action.entry.revision,
          detail,
        }
      : action
  );
}

/** Nothing when no cap is set: `planReconcile` reads a missing `maxAgentHosts` as no limit. */
const hostCapOf = (max: number | undefined) => (max === undefined ? {} : { maxAgentHosts: max });

let defaultHostCap: { max: number | undefined } | null = null;
/**
 * The most agent hosts this machine runs outside box mode, read once: what
 * `SWITCH_MAX_AGENT_HOSTS` names (the memory's answer when it is set to
 * something that is not a number), and no limit without it. An agent host at
 * rest holds far less than the session the memory formula counts, so that
 * formula would refuse agents a machine runs today.
 */
function agentHostCap(log: Logger): number | undefined {
  defaultHostCap ??= {
    max:
      machineCap(totalmem(), 'SWITCH_MAX_AGENT_HOSTS', process.env, {
        warn: (message: string) => log.warn(message),
      }).applied ?? undefined,
  };
  return defaultHostCap.max;
}

/**
 * The box model login an agent's definition picks (`modelLogin` in its
 * advanced configuration: a model provider's id), where more than one fits
 * its provider; undefined where it picks none.
 */
export function modelLoginOf(
  definition: Pick<AgentDefinition, 'advanced_config'>
): string | undefined {
  const value = definition.advanced_config[MODEL_LOGIN_FIELD];
  return typeof value === 'string' && value ? value : undefined;
}

export type ReconcileDeps = {
  store: ControllerStore;
  runtime: AgentRuntime;
  /**
   * Gets each agent's skills onto this machine as pieces (`skill-delivery.ts`).
   * Absent (tests), the definition's inline skills go in the config as before.
   */
  /**
   * Per agent whose newest config was too large to write, its largest part,
   * for its status (`config_too_large_part`). In memory: the next pass finds
   * it again.
   */
  configTooLarge?: Map<string, ConfigPart>;
  skills?: SkillDelivery;
  /** What definitions are checked against here, as it stands now (`definitionProblem`). */
  context: () => DefinitionContext;
  /**
   * Box mode (`ControllerDeps.box`): a given login's copies go as soon as it
   * is withdrawn or replaced, a removed agent's host is waited for, and a
   * restart for new credentials says nobody asked for it.
   */
  box?: boolean;
  /**
   * Makes the agent's credentials file name the relay and a token it accepts.
   * Resolves false when nothing changed, `'login'` when only the provider
   * login in it was given or changed (the relay still takes the old token, so
   * a running host keeps working), `'withdrawn'` when the login it named is
   * no longer to be used, and `'relay'` or true when the endpoint, hub or
   * token changed (a running host is cut off from the relay).
   */
  ensureCredentials: (
    agentId: string,
    provider: string,
    modelLogin?: string
  ) => Promise<CredentialChange>;

  /**
   * The login Switch gave the machine for `provider`, when its agents use it
   * rather than the machine's own; on a box with no login of its own, the
   * box's model login, the one the agent picked (`modelLogin`) first.
   */
  givenLogin: (provider: Provider, modelLogin?: string) => Promise<GivenLogin | null>;
  /**
   * Box mode, with a provider gateway: the CLI environment for an agent's
   * gateway-backed login (a local base URL and its opaque token), and for
   * Codex the configuration pointing it there, or null when the login isn't
   * one. Absent, logins go in the environment as they are.
   */
  gatewayEnv?: (agentId: string, login: GivenLogin) => Promise<GatewayCli | null>;
  /**
   * The local-app broker's MCP servers for `agentId`, when this controller
   * runs beside Console's broker; absent, sessions get no local-app tools.
   */
  localAppMcp?: (agentId: string) => Promise<LocalAppMcpServers | undefined>;
  /** The agent is no longer assigned here: the relay stops accepting its token. */
  forgetAgent: (agentId: string) => void;
  binaryPath: (provider: Provider) => Promise<string | null>;
  /**
   * Box mode: where a removed agent's files are, to delete them, and when its
   * leftover folders may go; absent, only its relay token goes.
   */
  removal?: AgentRemovalDeps & { leftovers: LeftoverWatch };
  now: () => number;
  log: Logger;
  /** Box mode: agents whose agent host is stopped until their next message; absent where none are. */
  rest?: { suspended(agentId: string): boolean; clear(agentId: string): void };
  /** Box mode: restarts owed for new credentials while a session was mid-turn; absent, none wait. */
  credentialRestarts?: CredentialRestarts;
  /** Outside box mode: the most agent hosts run at once; absent, from this machine's memory. */
  maxAgentHosts?: number;
};

function reasonFor(error: unknown): ReasonCode {
  if (error instanceof ReasonedError) return error.reason;
  return 'internal';
}

export type StartFailure = { reason: ReasonCode; detail: string };

/**
 * Starts or restarts one agent at its assigned revision. A failure is recorded
 * on the agent and returned, not thrown.
 */
export async function startAgent(
  action: StartAction,
  deps: ReconcileDeps
): Promise<StartFailure | null> {
  const { agentId, entry } = action;
  // A store that couldn't be asked for this revision waits for its retry;
  // the agent runs as it is. Any other revision goes at once.
  if (deps.skills && !deps.skills.due(agentId, entry.revision)) return null;
  const definition = effectiveDefinition(entry, deps.context());
  const nowMs = deps.now();
  const now = new Date(nowMs).toISOString();
  try {
    const provider = definition.provider;
    if (!isProvider(provider))
      throw new ReasonedError('definition_invalid', `Unknown provider '${provider}'.`);
    const modelLogin = modelLoginOf(definition);
    await deps.ensureCredentials(agentId, provider, modelLogin);
    const login = await deps.givenLogin(provider, modelLogin);
    const cwd = await deps.runtime.workingDirectory(agentId, definition.name, definition.directory);
    // Skills now travel in `SharedHostConfig.execution.skills` and are delivered
    // into each provider's session-isolated directory; prune any legacy `.switch/skills`.
    if (!deps.runtime.skillsAtLaunch) await syncDefinitionSkills(cwd, []);
    const binaryPath = await deps.binaryPath(provider);
    if (!binaryPath)
      throw new ReasonedError(
        'provider_not_installed',
        providerUnsupportedReason(provider, process.platform) ??
          `The ${provider} CLI was not found on this machine's PATH.`
      );
    const template = buildWatcherTemplate({
      agentId,
      provider,
      definition,
      cwd,
      credentialsPath: deps.runtime.credentialsPath(agentId, provider),
      binaryPath,
      localAppMcp: await deps.localAppMcp?.(agentId),
    });
    // What the CLI keeps once per machine that must stay this agent's own
    // (Qwen Code's saved memory): folders under the agent's state root.
    template.start.input.env = {
      ...template.start.input.env,
      ...providerAgentEnvironment(provider, deps.runtime.agentStateRoot(agentId)),
    };
    // A login Switch gave the machine: its environment goes in the agent's
    // configuration, and its files are written by the agent host, which then
    // runs in a process of its own.
    if (login) {
      // Box mode, through the provider gateway: the CLI gets its base URL and
      // token, never the login. With the gateway on, a login it can't front
      // isn't used at all: no login goes in the environment.
      const cli = deps.gatewayEnv
        ? await deps.gatewayEnv(agentId, login)
        : {
            env: providerLoginEnvironment(deps.runtime.agentStateRoot(agentId), login),
            codexConfig: null,
          };
      if (cli) template.start.input.env = { ...template.start.input.env, ...cli.env };
      // Before the agent's own configuration, so these keys stay at the top level.
      if (cli?.codexConfig && template.execution) {
        template.execution.codexConfig = `${cli.codexConfig}${template.execution.codexConfig}`;
        for (const room of Object.values(template.rooms ?? {}))
          room.codexConfig = `${cli.codexConfig}${room.codexConfig}`;
      }
    }
    const observation = await deps.runtime.observe(agentId);
    const replaceIdentity =
      action.replaceIdentity ||
      (observation.configured !== null &&
        (observation.configured.provider !== provider || observation.configured.cwd !== cwd));
    const restart = action.restart || replaceIdentity;
    /** The store whose pieces this launch's config names, tidied once it is written. */
    let piecesIn: PieceStore | null = null;
    if (deps.skills && template.execution) {
      // Pieces in the agent's store, named by digest, where its host reads
      // them: a host on this controller's bundle, or one this launch restarts
      // onto it. Elsewhere the bodies go in the config, as before.
      const store = deps.runtime.skillStore?.(agentId) ?? null;
      const readsPieces =
        store !== null && (restart || !(observation.alive && observation.outdated));
      const delivered = await deps.skills.deliver(
        agentId,
        entry.revision,
        definition,
        readsPieces ? store : null
      );
      if (delivered.kind === 'wait') return null;
      delete template.execution.skills;
      if (delivered.kind === 'index') {
        template.execution.skillIndex = delivered.index;
        piecesIn = store;
      } else if (delivered.skills.length > 0) {
        // A host that can't read pieces (an older launcher's) takes them in
        // its config, which it reads only up to `MAX_CONFIG_BYTES`: the last
        // ones go until it fits, and the status says which.
        const skills = [...delivered.skills];
        template.execution.skills = skills;
        const dropped: string[] = [];
        while (skills.length > 0 && Buffer.byteLength(JSON.stringify(template)) > MAX_CONFIG_BYTES)
          dropped.unshift(skills.pop()!.name);
        if (skills.length === 0) delete template.execution.skills;
        if (dropped.length > 0)
          deps.skills.noteDropped(agentId, {
            // A store it can't use is an older host on this machine's runtime
            // (until it is restarted onto this bundle); none, an older launcher.
            code: store === null ? 'launcher_outdated' : 'host_outdated',
            names: dropped,
          });
      }
    }
    // A config its host couldn't read back is never written: the agent keeps
    // the last one it has, started on it if its host is down, and says why
    // and what is large, rather than getting stuck.
    if (Buffer.byteLength(JSON.stringify(template)) > MAX_CONFIG_BYTES) {
      const part = largestConfigPart(template);
      deps.configTooLarge?.set(agentId, part);
      let running = observation.alive;
      const written =
        !running && observation.configured !== null
          ? ((await deps.runtime.writtenConfig?.(agentId)) ?? null)
          : null;
      if (written) {
        await deps.runtime.launch(agentId, written, {
          isolation: definition.isolation === 'isolated' || login ? 'isolated' : 'shared',
          restart: false,
          replaceIdentity: false,
          clearTakenOver: action.clearTakenOver,
        });
        running = true;
        deps.log.warn(
          'Started the agent on its last settings; its new ones are too large to load',
          {
            agentId,
          }
        );
      }
      throw new ReasonedError('config_too_large', configTooLargeDetail(part, running));
    }
    // Box mode: the host it starts writes the login it is given now, so a copy
    // of one withdrawn or replaced since must not outlive the host that used it.
    if (deps.box && (restart || !observation.alive))
      await forgetLogin(agentId, deps, 'its host starts');
    await deps.runtime.launch(agentId, template, {
      isolation: definition.isolation === 'isolated' || login ? 'isolated' : 'shared',
      restart,
      replaceIdentity,
      clearTakenOver: action.clearTakenOver,
      ...(action.asked === false ? { asked: false } : {}),
      ...(deps.runtime.skillsAtLaunch ? { skills: [] } : {}),
    });
    await deps.skills?.committed(agentId, piecesIn);
    deps.configTooLarge?.delete(agentId);
    deps.store.recordApplied(agentId, entry.revision, now);
    // Whatever (re)started its host (a reconcile, a wake, an owner's
    // restart), it now runs on the credentials as written: no restart is owed
    // for them. A running host only handed a new definition still is.
    if (restart || !observation.alive) deps.credentialRestarts?.settle(agentId);
    if (action.relaunch && (restart || !observation.alive))
      deps.store.recordRestart(agentId, nowMs);
    deps.log.info('Started agent', { agentId, revision: entry.revision, why: action.why });
    return null;
  } catch (error) {
    if (error instanceof LaunchOutcomeUnknown) {
      // Maybe done, maybe not: nothing recorded either way. The revision stays
      // unapplied, so the next pass launches again, with a newer id, over it.
      deps.log.warn('A launch went unanswered; trying again on the next pass', {
        agentId,
        revision: entry.revision,
        code: error.code,
      });
      return null;
    }
    const reason = reasonFor(error);
    const detail = errorMessage(error);
    if (action.skillsRetry && reason !== 'config_too_large') {
      // The host runs what it was given; only its skills are behind, and
      // they are tried again, later.
      deps.skills?.launchFailed(agentId);
      deps.log.warn('Could not relaunch an agent to bring its skills in line; trying again later', {
        agentId,
        error: detail,
      });
      return null;
    }
    deps.store.recordFailure(agentId, { revision: entry.revision, reason, detail }, now);
    deps.log.error('Could not start agent', {
      agentId,
      revision: entry.revision,
      reason,
      error: detail,
    });
    return { reason, detail };
  }
}

/** The part of an agent's config that is largest, when it is too large to write. */
export type ConfigPart = 'instructions' | 'rooms' | 'skills';

export function largestConfigPart(template: SharedHostConfig): ConfigPart {
  const size = (value: unknown) =>
    value === undefined ? 0 : Buffer.byteLength(JSON.stringify(value));
  const parts: [ConfigPart, number][] = [
    ['instructions', size(template.execution?.context) + size(template.execution?.instructions)],
    ['rooms', size(template.rooms)],
    ['skills', size(template.execution?.skills)],
  ];
  return parts.reduce((largest, part) => (part[1] > largest[1] ? part : largest))[0];
}

/** What an agent's status says when its config is too large to write. */
export function configTooLargeDetail(part: ConfigPart, running: boolean): string {
  const what = running
    ? "This agent's settings are too large for this device to load, so it keeps running with its last settings."
    : "This agent's settings are too large for this device to load, so it isn't running.";
  const fix = {
    instructions: 'Its instructions are the largest part: shorten them.',
    // Each room with settings of its own carries a full copy of the agent's
    // setup: the count of rooms, not their instructions, makes it large.
    rooms:
      "Its settings for particular rooms are the largest part, since each of those rooms carries a full copy of its setup: clear them in rooms that don't need them, or take it out of rooms it doesn't need.",
    skills: 'Its skills are the largest part: detach one, or update Switch on this device.',
  }[part];
  return `${what} ${fix}`;
}

/**
 * The agents due another try at their skills (`SkillDelivery.retryDue`), and
 * any running at their revision whose pieces, checked once after this
 * controller starts, don't all match what is assigned: one left out or kept
 * at its previous version before a restart, or a piece deleted since. What
 * was written is the record, not this controller's memory.
 */
async function skillsRetryDue(
  assignment: Assignment,
  rows: AgentRow[],
  observations: Map<string, AgentObservation>,
  deps: ReconcileDeps
): Promise<Set<string>> {
  const skills = deps.skills!;
  const due = skills.retryDue();
  const applied = new Map(rows.map((row) => [row.agentId, row.appliedRevision]));
  for (const entry of assignment.agents) {
    const agentId = entry.agent_id;
    if (
      entry.desired_state !== 'running' ||
      !observations.get(agentId)?.alive ||
      applied.get(agentId) !== entry.revision ||
      !skills.unchecked(agentId) ||
      due.has(agentId) ||
      // A wait set after a launch that failed is kept, not checked past.
      skills.waiting(agentId)
    )
      continue;
    const store = deps.runtime.skillStore?.(agentId) ?? null;
    if (store && !(await skills.check(agentId, entry.definition, store))) due.add(agentId);
  }
  return due;
}

/**
 * Box mode: the given login's copies under the agent's host root go
 * (`AgentRuntime.forgetProviderLogin`), with why in the log.
 */
async function forgetLogin(agentId: string, deps: ReconcileDeps, why: string): Promise<void> {
  await deps.runtime.forgetProviderLogin(agentId);
  deps.log.info('Deleted the agent’s login copies', { agentId, why });
}

/**
 * Box mode: restarts the running agents on `provider` whose host is alive,
 * after a login their CLI keeps itself (Cursor's, Antigravity's) was signed
 * out on the box: a host keeps a login it has loaded, so it would carry on
 * answering on it. A resting host loads none until its next message, which
 * then finds the provider signed out. Answers the agents restarted.
 */
export async function restartAgentsOn(
  provider: Provider,
  assignment: Assignment | null,
  deps: ReconcileDeps
): Promise<string[]> {
  const restarted: string[] = [];
  for (const entry of assignment?.agents ?? []) {
    if (entry.desired_state !== 'running') continue;
    if (effectiveDefinition(entry, deps.context()).provider !== provider) continue;
    if (!(await deps.runtime.observe(entry.agent_id)).alive) continue;
    await startAgent(
      {
        kind: 'start',
        agentId: entry.agent_id,
        entry,
        restart: true,
        replaceIdentity: false,
        clearTakenOver: false,
        relaunch: true,
        asked: false,
        why: `its ${provider} sign-in was signed out on this machine`,
      },
      deps
    );
    restarted.push(entry.agent_id);
  }
  return restarted;
}

/** Carries out one action. Per-agent failures are recorded on the agent and logged. */
export async function executeAction(action: Action, deps: ReconcileDeps): Promise<void> {
  const now = new Date(deps.now()).toISOString();
  // Box mode: stopped, removed, invalid or started at a new revision, so no
  // longer waiting for its next message: that message neither starts it nor
  // is kept for it.
  if (action.kind !== 'hold' && deps.rest?.suspended(action.agentId))
    deps.rest.clear(action.agentId);
  // Stopped or gone: nothing owed. A start settles it in `startAgent`.
  if (action.kind === 'stop' || action.kind === 'remove' || action.kind === 'invalid')
    deps.credentialRestarts?.settle(action.agentId);
  switch (action.kind) {
    case 'start':
      await startAgent(action, deps);
      return;
    case 'stop':
      if (action.write) await deps.runtime.stop(action.agentId, { wait: false });
      deps.store.recordApplied(action.agentId, action.revision, now);
      deps.log.info('Stopped agent', { agentId: action.agentId, revision: action.revision });
      return;
    case 'remove':
      // An id that was never safe to put in a path never got an agent host or a key.
      if (isSafeId(action.agentId)) {
        if (deps.box) await removeAgent(action.agentId, deps);
        else {
          await deps.runtime.stop(action.agentId, { wait: false });
          await deps.runtime.deleteCredentials(action.agentId);
        }
      }
      deps.forgetAgent(action.agentId);
      deps.skills?.forget(action.agentId);
      deps.store.deleteAgent(action.agentId);
      deps.log.info(
        deps.box
          ? 'Agent is no longer assigned here; stopped it and deleted its files'
          : 'Agent is no longer assigned here; stopped it and deleted its relay token',
        { agentId: action.agentId }
      );
      return;
    case 'invalid':
      if (action.stop) await deps.runtime.stop(action.agentId, { wait: false });
      deps.store.recordFailure(
        action.agentId,
        { revision: action.revision, reason: action.reason, detail: action.detail },
        now
      );
      deps.log.error('Agent definition cannot be applied', {
        agentId: action.agentId,
        detail: action.detail,
      });
      return;
    case 'unreadable':
      deps.store.recordFailure(
        action.agentId,
        { revision: action.revision, reason: 'internal', detail: action.detail },
        now
      );
      deps.log.error('Agent’s saved config can’t be read; leaving it as it is', {
        agentId: action.agentId,
      });
      return;
    case 'readable':
      deps.store.clearFailure(action.agentId);
      return;
    case 'over_capacity': {
      // Said once per revision and detail, not on every pass.
      const failure = deps.store.agent(action.agentId)?.failure;
      if (
        failure?.revision === action.revision &&
        failure.reason === 'capacity_exceeded' &&
        failure.detail === action.detail
      )
        return;
      deps.store.recordFailure(
        action.agentId,
        { revision: action.revision, reason: 'capacity_exceeded', detail: action.detail },
        now
      );
      deps.log.warn('Not starting an agent host: this machine runs as many as it has room for', {
        agentId: action.agentId,
        detail: action.detail,
      });
      return;
    }
    case 'hold':
      // A restart owed for new credentials is re-planned every pass until the
      // turn ends: said when it starts waiting, not on every status poll.
      if (action.owedCredentials && deps.credentialRestarts?.firstHold(action.agentId) === false)
        return;
      deps.log.warn('Leaving agent as it is', { agentId: action.agentId, why: action.why });
      return;
  }
}

/**
 * Box mode: removes an agent from this machine: its login copies first,
 * whatever follows, then its agent host stopped and waited for. Its folders
 * and session folders go at the end of the same reconcile, once its host is
 * proven gone (`removeLeftovers`).
 */
async function removeAgent(agentId: string, deps: ReconcileDeps): Promise<void> {
  if (deps.removal) {
    const { deleteLoginCopies, logRemoval } = await import('./box/agent-removal');
    logRemoval(deps.log, agentId, 'login copies', await deleteLoginCopies(deps.removal, agentId));
  }
  await deps.runtime.stop(agentId, { wait: true });
  await deps.runtime.deleteCredentials(agentId);
}

/**
 * Deletes what is left on disk of agents this machine no longer runs: neither
 * assigned nor known to the store. That is an agent removed, one removed
 * while the controller was not running, or one removed before removal deleted
 * folders (box A held 55 such on 27 Oct). Called only straight after a
 * successful fetch of `assignment`, and only for agents `LeftoverWatch` says
 * have been missing long enough. One whose agent host is still running is
 * left alone, and found again by a later reconcile.
 */
export async function removeLeftovers(assignment: Assignment, deps: ReconcileDeps): Promise<void> {
  if (!deps.removal) return;
  const { deleteAgentFolders, deleteLoginCopies, leftoverAgents, logRemoval } =
    await import('./box/agent-removal');
  const keep = new Set<string>([
    ...assignment.agents.map((entry) => entry.agent_id),
    ...deps.store.agents().map((row) => row.agentId),
  ]);
  const candidates = await leftoverAgents(deps.removal.layout, keep);
  for (const agentId of deps.removal.leftovers.due(
    candidates,
    assignment.agents.length,
    deps.now()
  )) {
    if ((await deps.runtime.observe(agentId)).alive && !(await stopLeftover(agentId, deps)))
      continue;
    logRemoval(deps.log, agentId, 'login copies', await deleteLoginCopies(deps.removal, agentId));
    logRemoval(deps.log, agentId, 'folders', await deleteAgentFolders(deps.removal, agentId));
  }
}

/**
 * A removed agent's host still running: stopped and waited for, as removal
 * does, since nothing else will stop it, and it may still hold its relay
 * connection and its web access. True once it is proven gone. One that will
 * not stop keeps its folders, and is tried again on the next sweep.
 */
async function stopLeftover(agentId: string, deps: ReconcileDeps): Promise<boolean> {
  try {
    await deps.runtime.stop(agentId, { wait: true });
  } catch (error) {
    deps.log.error('Could not stop a removed agent’s host; its folders are kept for now', {
      agentId,
      error: errorMessage(error),
    });
    return false;
  }
  if ((await deps.runtime.observe(agentId)).alive) {
    deps.log.error('A removed agent’s host is still running after a stop; its folders are kept', {
      agentId,
    });
    return false;
  }
  deps.log.info('Stopped a removed agent’s host that was still running', { agentId });
  return true;
}

/**
 * Observes every agent, plans, and carries the plan out in order. With
 * `fetched` (box mode: the assignment was just fetched from Switch, not held
 * from an earlier fetch), removed agents' leftover folders are considered too.
 */
export async function reconcile(
  assignment: Assignment,
  deps: ReconcileDeps,
  options: { fetched?: boolean } = {}
): Promise<Action[]> {
  const observations = new Map<string, AgentObservation>();
  const credentialsChanged = new Set<string>();
  const loginOnly = new Set<string>();
  const context = deps.context();
  for (const entry of assignment.agents) {
    // An id that cannot name a directory has nothing on disk to observe.
    if (!isSafeId(entry.agent_id)) {
      observations.set(entry.agent_id, emptyObservation());
      continue;
    }
    // Observed even when it cannot be applied: one running under what is no
    // longer allowed here is stopped.
    try {
      observations.set(entry.agent_id, await deps.runtime.observe(entry.agent_id));
    } catch (error) {
      // One agent's files that can't be read hold back that agent only.
      deps.log.error('Could not read an agent’s files on this machine; leaving it as it is', {
        agentId: entry.agent_id,
        error: errorMessage(error),
      });
      observations.set(entry.agent_id, { ...emptyObservation(), configProblem: 'unobservable' });
      continue;
    }
    if (entry.desired_state !== 'running' || definitionProblem(entry, context)) continue;
    try {
      const change = await deps.ensureCredentials(
        entry.agent_id,
        entry.definition.provider,
        modelLoginOf(entry.definition)
      );
      if (change) credentialsChanged.add(entry.agent_id);
      if (deps.box) {
        if (change === 'login') loginOnly.add(entry.agent_id);
        // The relay cut the old host off, or the login it runs on was
        // withdrawn: it restarts at once, owing nothing.
        else if (change) deps.credentialRestarts?.settle(entry.agent_id);
        // A withdrawn login's copy goes now, resting agent or not, not when
        // its host next starts.
        if (change === 'withdrawn')
          await forgetLogin(entry.agent_id, deps, 'the login was withdrawn');
        // An agent whose host isn't running (resting, stopped, failed, never
        // started) isn't using its copy of a login that has just changed: it
        // goes now, and the host's next start writes the new one.
        else if (change === 'login' && !observations.get(entry.agent_id)?.alive)
          await forgetLogin(
            entry.agent_id,
            deps,
            'the login changed while its host is not running'
          );
      }
    } catch (error) {
      // Starting it writes them again, and records the failure on the agent.
      deps.log.error('Could not write an agent’s relay credentials', {
        agentId: entry.agent_id,
        error: errorMessage(error),
      });
    }
  }
  const owedRestarts = deps.credentialRestarts;
  if (owedRestarts) {
    for (const agentId of loginOnly) owedRestarts.owe(agentId, deps.now());
    for (const agentId of owedRestarts.owed().keys()) credentialsChanged.add(agentId);
  }
  // What a start would attach for each live agent now, so a host still holding
  // the previous broker's endpoints (a Console restart rebinds them) is restarted.
  // Skip agents whose discovery read returned undefined (file absent during
  // Console startup/shutdown or unreadable) so we do not bounce hosts to empty
  // servers and back.
  const localMcpSignatures = new Map<string, string>();
  if (deps.localAppMcp) {
    for (const entry of assignment.agents) {
      if (entry.desired_state !== 'running' || !observations.get(entry.agent_id)?.alive) continue;
      const servers = await deps.localAppMcp(entry.agent_id);
      if (servers === undefined) continue;
      localMcpSignatures.set(entry.agent_id, localAppMcpSignature(servers));
    }
  }
  const rows = deps.store.agents();
  const skillsDue = deps.skills ? await skillsRetryDue(assignment, rows, observations, deps) : null;
  const actions = planReconcile({
    assignment,
    context,
    rows,
    observations,
    credentialsChanged,
    ...(deps.localAppMcp ? { localMcpSignatures } : {}),
    nowMs: deps.now(),
    ...(skillsDue ? { skillsRetryDue: skillsDue } : {}),
    ...(deps.box ? { box: true } : hostCapOf(deps.maxAgentHosts ?? agentHostCap(deps.log))),
    ...(owedRestarts ? { credentialsOwedSince: owedRestarts.owed() } : {}),
    ...(deps.rest
      ? {
          suspended: new Set(
            assignment.agents
              .map((entry) => entry.agent_id)
              .filter((agentId) => deps.rest?.suspended(agentId))
          ),
        }
      : {}),
  });
  // Retries due that this pass doesn't start wait for one that does.
  if (skillsDue)
    deps.skills!.planned(
      skillsDue,
      new Set(actions.filter((action) => action.kind === 'start').map((action) => action.agentId))
    );
  for (const action of actions) {
    try {
      await executeAction(action, deps);
    } catch (error) {
      deps.log.error('Reconcile step failed', {
        agentId: action.agentId,
        action: action.kind,
        error: errorMessage(error),
      });
    }
  }
  if (options.fetched && deps.removal)
    try {
      await removeLeftovers(assignment, deps);
    } catch (error) {
      deps.log.error('Could not clear removed agents’ leftover files', {
        error: errorCode(error),
      });
    }
  return actions;
}

/**
 * What `ensureCredentials` changed for an agent: nothing (`false`), or the
 * reason its host must pick up new credentials. Box only for now: the box
 * tells a login change, a withdrawn login and a moved relay apart.
 *
 * - `'login'`: a login replaced by another; the host restarts once its turn ends.
 * - `'given'`: a login where the agent had none, so no turn can be using one:
 *   the host restarts at once, as for a moved relay.
 * - `'withdrawn'`: the login taken back; the host restarts at once.
 * - `'relay'`: a new relay endpoint or token.
 */
export type CredentialChange = false | 'login' | 'given' | 'withdrawn' | 'relay' | boolean;

export { syncDefinitionSkills } from './skills';

/** What a gateway-backed login gives an agent's CLI: its environment, and Codex's configuration (TOML). */
export type GatewayCli = { env: Record<string, string>; codexConfig: string | null };
