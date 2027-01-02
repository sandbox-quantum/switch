import {
  loginVariables,
  PROVIDER_RUNTIMES,
  type SharedHostConfig,
  skillIndexSchema,
  watcherHealthFileSchema,
} from '@switch-console/agent-providers';
import { z } from 'zod';
import { LaunchOutcomeUnknown } from '../errors';
import type { HostTickets } from '../host-tickets';
import type { AgentObservation, AgentRunner, LaunchOptions, RelayCredentials } from '../runtime';
import type { PieceStore } from '../skill-delivery';
import { isOpenCodeGatewayAuth } from './gateway-logins';
import { keptLoginVariables } from './kept-logins';
import type { LauncherLink } from './launcher-link';
import {
  encodeLine,
  type HostFailure,
  LAUNCHER_ORDER_LINE_MAX,
  type ReplyCode,
  launcherGivesLaunchReasons,
  launcherTakesPieces,
} from './launcher-protocol';
import type { OwnerMarkers } from './owner-marker';

/**
 * Runs agent hosts through the launcher, in place of
 * `DetachedRuntime`, behind the same `AgentRunner` seam: the controller orders,
 * the launcher in the agents container does. Every launch gets a fresh launch
 * id, a marker for that launch alone, and a one-time ticket the host must
 * present at its hub `hello` (C2, C8, C9). The controller's credential, the
 * gateway token and the marker key never cross.
 */
/**
 * Variables that can carry a credential. On a split box a given login must
 * never reach the agents container: logins come through the provider gateway.
 * Cursor's and Antigravity's browser sign-ins, kept in the agents' home, are
 * one exception, and never travel in a launch's environment. The other is a
 * key given for a provider whose agents hold it (`keptLoginVariables`:
 * Copilot's, Droid's, Cline's, Junie's), allowed in its own variable only, for
 * an agent or check on that provider. Otherwise, for each of these, a launch
 * allows only an empty value (how a login is cleared) or one of the gateway's
 * own per-agent tokens (`swpg_…`), and refuses anything else before anything
 * is ordered.
 */
export const CREDENTIAL_ENV_KEYS = [
  'ANTHROPIC_API_KEY',
  'ANTHROPIC_AUTH_TOKEN',
  'CLAUDE_CODE_OAUTH_TOKEN',
  'OPENAI_API_KEY',
  'CODEX_API_KEY',
  'CURSOR_API_KEY',
  'GEMINI_API_KEY',
  'GOOGLE_API_KEY',
  'GOOGLE_APPLICATION_CREDENTIALS',
  'GOOGLE_CLOUD_ACCESS_TOKEN',
  'AZURE_OPENAI_API_KEY',
  'OPENROUTER_API_KEY',
  'GH_TOKEN',
  'GITHUB_TOKEN',
  'COPILOT_GITHUB_TOKEN',
] as const;

/** Every variable a provider's given login goes in (`loginVariables`), held to the same rule. */
const LOGIN_VARIABLES: readonly string[] = PROVIDER_RUNTIMES.flatMap((runtime) =>
  loginVariables(runtime)
);

/** Any other name that looks like it carries a secret is held to the same rule. */
const CREDENTIAL_NAME =
  /^AWS_|(^|_)(API_KEY|AUTH_TOKEN|OAUTH_TOKEN|ACCESS_TOKEN|SECRET|SECRET_KEY|PASSWORD|CREDENTIALS|PRIVATE_KEY|SESSION_TOKEN)$/;
const GATEWAY_TOKEN = /^swpg_[A-Za-z0-9_-]{16,256}$/;

/**
 * Variables `CREDENTIAL_NAME` takes for secrets (`AWS_…`) that a gateway plan
 * sets to what is no secret, allowed only with a value of that shape: a
 * Bedrock login's region, the gateway's own address for the AWS SDK's Bedrock
 * runtime, and two switches.
 */
const NOT_SECRET: Readonly<Record<string, RegExp>> = {
  AWS_REGION: /^[a-z]{2}(-[a-z]+)+-\d$/,
  AWS_ENDPOINT_URL_BEDROCK_RUNTIME: /^http:\/\/[A-Za-z0-9.-]{1,253}:\d{1,5}$/,
  AWS_BEDROCK_FORCE_HTTP1: /^1$/,
  AWS_EC2_METADATA_DISABLED: /^true$/,
};

const isGatewayToken = (value: string) => GATEWAY_TOKEN.test(value);

/**
 * The credential-carrying variables in `env` whose value is neither empty nor
 * a gateway token, but those in `kept` (the provider's own kept-key
 * variables). OpenCode's inline sign-in (`OPENCODE_AUTH_CONTENT`) is held
 * to the same rule: only the one `openCodeGatewayEnv` gives, around a gateway token.
 */
export function credentialsCrossing(
  env: Record<string, string>,
  kept: readonly string[] = []
): string[] {
  return Object.entries(env)
    .filter(([name, value]) =>
      kept.includes(name) || (Object.hasOwn(NOT_SECRET, name) && NOT_SECRET[name]!.test(value))
        ? false
        : name === 'OPENCODE_AUTH_CONTENT'
          ? value !== '' && !isOpenCodeGatewayAuth(value, isGatewayToken)
          : ((CREDENTIAL_ENV_KEYS as readonly string[]).includes(name) ||
              LOGIN_VARIABLES.includes(name) ||
              CREDENTIAL_NAME.test(name)) &&
            value !== '' &&
            !isGatewayToken(value)
    )
    .map(([name]) => name)
    .sort();
}

const CONFIG_PROBLEMS = ['too_large', 'newer', 'damaged'] as const;
const SKILL_INDEX_STATES = ['present', 'missing', 'damaged'] as const;

/** `{[key]: value}` when `value` is one of `codes`, nothing otherwise. */
function known<const T extends readonly string[], K extends string>(
  codes: T,
  value: string | null | undefined,
  key: K
): { [P in K]?: T[number] } {
  return value && (codes as readonly string[]).includes(value)
    ? ({ [key]: value } as { [P in K]?: T[number] })
    : {};
}

/** What the controller takes from an `observe` reply: these fields and nothing else. */
const observationSchema = z
  .object({
    alive: z.boolean(),
    health: z.unknown().nullable(),
    // Any string is read, but only a known code is believed; anything else is `other`.
    failure: z.string().max(64).nullable(),
    outdated: z.boolean(),
    // Codes from a newer launcher this controller doesn't know read as absent.
    configProblem: z.string().max(32).nullable().optional(),
    skillIndex: z.string().max(32).nullable().optional(),
  })
  .strict();
/**
 * The status line for each reason a host isn't running: fixed words of the
 * controller's own, never text from the launcher. The
 * credentials line keeps the words `isCredentialFailure` looks for.
 */
const FAILURE_LINES: Record<HostFailure | ReplyCode | 'bad_observation', string> = {
  credentials_rejected: 'Switch rejected the agent credentials.',
  provider_missing: 'The provider’s CLI was not found in the agents container.',
  host_failed:
    'The agent host stopped with a failure; its worker log in the agents container says why.',
  other: 'The agent host reported a failure.',
  bad_template: 'The launcher refused the agent’s configuration.',
  bad_directory: 'The agent’s working directory is outside the agents’ folders.',
  unknown_agent: 'The launcher has not started this agent.',
  failed: 'The launcher could not answer for this agent.',
  launcher_lost: 'The launcher in the agents container is not connected.',
  timed_out: 'The launcher did not answer in time.',
  bad_observation: 'The launcher’s answer about this agent could not be read.',
  host_identity_changed:
    'The agent’s saved configuration names another session, agent, provider or working directory, so its host was not started over it.',
  launch_failed:
    'The launcher could not start the agent host; its log in the agents container says which step failed.',
};

/**
 * Why a launch failed, in the controller's own words. `failed` comes from a
 * launcher that does not give reasons (or a launch overtaken by a newer one).
 */
export function launchFailureLine(code: ReplyCode): string {
  return code === 'failed'
    ? 'The launcher gave no reason; its log in the agents container may say why.'
    : failureLine(code);
}

/** A failure code from the launcher, as the status line to show; an unknown code is `other`. */
export function failureLine(code: string): string {
  return FAILURE_LINES[
    (Object.hasOwn(FAILURE_LINES, code) ? code : 'other') as keyof typeof FAILURE_LINES
  ];
}

const healthSchema = watcherHealthFileSchema.extend({ current: z.boolean() }).strict();

export class LauncherRunner implements AgentRunner {
  /**
   * Launch ids go up from the controller's clock at start, so one from before
   * a controller restart is never handed out again.
   */
  private nextLaunch: number;
  private readonly launches = new Map<string, number>();
  /** A launch ordered and not yet answered: its host may say hello before the reply arrives. */
  private readonly pending = new Map<string, number>();

  constructor(
    private readonly deps: {
      link: Pick<LauncherLink, 'order'> & Partial<Pick<LauncherLink, 'launcherFeatures'>>;
      tickets: HostTickets;
      markers: Pick<OwnerMarkers, 'markerForLaunch'>;
      /** The agent's relay credentials, as the controller issued them. */
      credentials: (agentId: string) => RelayCredentials | null;
      now?: () => number;
    }
  ) {
    this.nextLaunch = (deps.now ?? Date.now)();
  }

  /**
   * The agent's skill pieces on the agents' volume, written by the launcher:
   * each order awaited, so a piece is there before the launch that names it.
   * An order not done (refused, or not answered in time) throws.
   */
  pieceStore(agentId: string): PieceStore {
    const done = (what: string, reply: { ok: boolean; code?: string }) => {
      if (!reply.ok) throw new Error(`The launcher did not ${what} (${reply.code ?? 'failed'}).`);
    };
    return {
      present: async (refs) => {
        const reply = await this.deps.link.order({
          kind: 'skills-present',
          agentId,
          refs: refs.map(({ name, digest }) => ({ name, digest })),
        });
        done('list the agent’s skills', reply);
        return new Set(reply.present ?? []);
      },
      write: async (piece) => {
        const order = {
          kind: 'skill-piece' as const,
          agentId,
          name: piece.name,
          digest: piece.digest,
          files: [...piece.files].map(([path, data]) => ({ path, bytes: data.toString('base64') })),
        };
        // Measured as it goes on the line: one piece always fits, and one that
        // doesn't is never sent.
        if (Buffer.byteLength(encodeLine({ ...order, id: 0 })) > LAUNCHER_ORDER_LINE_MAX)
          throw new Error(`The skill ${piece.name} is too large for a launcher order.`);
        done(`write the skill ${piece.name}`, await this.deps.link.order(order));
      },
      prune: async (keep) => {
        done(
          'tidy the agent’s skills',
          await this.deps.link.order({ kind: 'skills-prune', agentId, keep: [...keep] })
        );
      },
      written: async () => {
        const reply = await this.deps.link.order({ kind: 'skills-index', agentId });
        done('say which skills the agent’s config names', reply);
        if (reply.index === undefined) return null;
        const index = skillIndexSchema.safeParse(reply.index);
        if (!index.success)
          throw new Error('The launcher answered with an index of another shape.');
        return index.data;
      },
    };
  }

  /** The launch the agent's current host was started as, or null. */
  launchOf(agentId: string): number | null {
    return this.launches.get(agentId) ?? null;
  }

  /**
   * The launch a ticket must belong to, for the hub to take it: the one being
   * ordered, else the current one.
   */
  currentLaunch(agentId: string): number | null {
    return this.pending.get(agentId) ?? this.launches.get(agentId) ?? null;
  }

  async launch(agentId: string, template: SharedHostConfig, options: LaunchOptions): Promise<void> {
    const credentials = this.deps.credentials(agentId);
    if (!credentials) throw new Error('The agent has no relay credentials to launch with.');
    const crossing = credentialsCrossing(
      template.start.input.env ?? {},
      keptLoginVariables(template.start.provider)
    );
    if (crossing.length > 0)
      throw new Error(
        `Not launching: the agent’s start carries a credential (${crossing.join(', ')}), which never goes to the agents container on this box. Logins reach agents through the provider gateway, or as their provider's own kept key.`
      );
    const launchId = this.nextLaunch++;
    this.pending.set(agentId, launchId);
    const reply = await this.deps.link.order({
      kind: 'launch',
      agentId,
      launchId,
      template: template as unknown as Record<string, unknown>,
      marker: this.deps.markers.markerForLaunch(agentId, launchId),
      ticket: this.deps.tickets.mint(agentId, launchId),
      // The relay token, hub and controller only: logins come through the credential gateway.
      credentials: {
        endpoint: credentials.endpoint,
        token: credentials.token,
        hub: credentials.hub,
        ...(credentials.controllerId ? { controllerId: credentials.controllerId } : {}),
      },
      // Made there when inside the workspaces folder, as a host here would have it made.
      directory: template.start.input.cwd,
      skills: [...(options.skills ?? [])],
      restart: options.restart,
      replaceIdentity: options.replaceIdentity,
      clearTakenOver: options.clearTakenOver,
      ...(launcherGivesLaunchReasons(this.deps.link.launcherFeatures)
        ? { reasons: true as const }
        : {}),
    });
    if (this.pending.get(agentId) === launchId) this.pending.delete(agentId);
    // Not answered: the launcher may still finish it. Its outcome is unknown,
    // not failed: the next launch, with a newer id, waits for it and lands.
    if (!reply.ok && (reply.code === 'timed_out' || reply.code === 'launcher_lost'))
      throw new LaunchOutcomeUnknown(reply.code);
    if (!reply.ok) {
      this.deps.tickets.forget(agentId);
      const code = reply.code ?? 'failed';
      throw new Error(
        `The launcher did not start the agent host (${code}): ${launchFailureLine(code)}`
      );
    }
    this.launches.set(agentId, launchId);
  }

  async stop(agentId: string, options: { wait: boolean; asked?: boolean }): Promise<void> {
    this.deps.tickets.forget(agentId);
    this.pending.delete(agentId);
    const reply = await this.deps.link.order({
      kind: 'stop',
      agentId,
      wait: options.wait,
      asked: options.asked ?? true,
    });
    this.launches.delete(agentId);
    if (!reply.ok)
      throw new Error(`The launcher did not stop the agent host (${reply.code ?? 'failed'}).`);
  }

  async observe(agentId: string): Promise<AgentObservation> {
    // What is wrong with its config and skill index, from a launcher that can say.
    const extras = launcherTakesPieces(this.deps.link.launcherFeatures);
    const reply = await this.deps.link.order({
      kind: 'observe',
      agentId,
      ...(extras ? { extras: true as const } : {}),
    });
    const none = (failure: string): AgentObservation => ({
      alive: false,
      configured: null,
      flags: null,
      health: null,
      failure,
      takenOver: null,
      outdated: false,
      unobserved: true,
    });
    // Not answered (the launcher lost or slow): said by its fixed code.
    if (!reply.ok) return none(failureLine(reply.code ?? 'failed'));
    // Untrusted: exactly these fields, each checked; anything else and it counts as not seen.
    const seen = observationSchema.safeParse(reply.observation);
    if (!seen.success) return none(failureLine('bad_observation'));
    const health = seen.data.health === null ? null : healthSchema.safeParse(seen.data.health);
    return {
      alive: seen.data.alive,
      configured: null,
      flags: null,
      health: health?.success ? health.data : null,
      failure: seen.data.failure === null ? null : failureLine(seen.data.failure),
      takenOver: null,
      outdated: seen.data.outdated,
      ...known(CONFIG_PROBLEMS, seen.data.configProblem, 'configProblem'),
      ...known(SKILL_INDEX_STATES, seen.data.skillIndex, 'skillIndex'),
    };
  }

  async close(): Promise<void> {}
}
