import { sealedLoginSchema } from '@switch-console/agent-providers';
import { GROK_BUILD_FLAG } from '@switch-console/shared';
import { z } from 'zod';
import { PROVIDERS } from './providers';

/** No box has a petabyte: a memory reading past this is not a reading. */
export const MEMINFO_MAX_BYTES = 2 ** 50;

/**
 * The wire messages between this controller and Management, as v1 uses them.
 * Field names and types follow `docs/design/controller-contract-v1.md`; where
 * v1 deliberately differs (the definition's shape, the controller stream) it
 * follows `docs/design/agent-controllers-v1.md`.
 *
 * Received messages are parsed with `z.object`, which drops fields it does not
 * know: the contract has receivers ignore unknown fields. A value outside a
 * known enum is read as `unknown` rather than failing the whole message.
 */

export const PROTOCOL_VERSION = 2;

/**
 * What this controller can do, listed in its status (`controller.features`)
 * so Switch offers only what it accepts: every controller reports the same
 * version. A controller older than the field lists nothing.
 * `provider.login.browser`: it runs a `provider.login` with `method: "browser"`.
 * `skills.isolated`: it delivers multi-file skills per session without writing into `<cwd>`.
 * `skills.pieces`: it takes an agent's skills as an index of digests (`skill_index`) and
 * downloads each piece it lacks, instead of bodies inline.
 * `skills.rooms`: it puts the room skills its index names in `rooms` on disk for the agent's
 * sessions in each room, beside its own; listed only with `skills.pieces`.
 * `provider.login.kiro_choice`: a Kiro browser sign-in takes `params.kiro`,
 * the account to sign in with (Builder ID, Google, GitHub or Identity Center).
 */
export const CONTROLLER_FEATURES = [
  'provider.login.browser',
  'skills.isolated',
  'skills.pieces',
  'skills.rooms',
  'provider.login.kiro_choice',
] as const;
/**
 * Listed beside those only by a controller that delivers agent secrets: it
 * keeps a sealing key and runs agents' sessions in its own process, as its
 * own OS user, where the secrets it opens reach them.
 */
export const AGENT_SECRETS_FEATURE = 'agent.secrets';
/**
 * What a Switch Cloud box's controller can do besides (`controller.features`).
 * `provider.model_logins`: it takes box model logins (`model:<model
 * provider>`), and signs a provider with no login of its own in with one.
 * `provider.antigravity_vertex`: it runs Antigravity on a Vertex AI login,
 * its own or the box's, through the provider gateway.
 */
export const BOX_CONTROLLER_FEATURES = [
  'provider.model_logins',
  'provider.antigravity_vertex',
] as const;
/**
 * Listed too by a supervised controller (run by Switch Console or as a
 * service): it runs a `controller.restart`, since something starts it again
 * once it ends.
 */
export const RESTART_FEATURE = 'controller.restart';
/**
 * Listed instead by a controller run by hand: it refuses a `controller.restart`
 * (`not_supervised`). Releases older than both list neither, so Switch can't
 * tell which they are.
 */
export const UNSUPERVISED_FEATURE = 'controller.unsupervised';
/** How Switch bounds the list: at most 32 names, each of this form. */
export const MAX_CONTROLLER_FEATURES = 32;
export const CONTROLLER_FEATURE_PATTERN = /^[a-z0-9][a-z0-9._-]{0,63}$/;

export { PROVIDERS };
/** A provider id this controller has both a plugin and a runtime for. */
export type Provider = string;

export function isProvider(value: string): value is Provider {
  return PROVIDERS.includes(value);
}

/** The contract's reason codes, plus the ones v1 adds. */
export const REASON_CODES = [
  'protocol_unsupported',
  'token_expired',
  'controller_revoked',
  'not_assigned',
  'taken_over',
  'stale_generation',
  'unknown_connection',
  'already_claimed',
  'cancelled',
  'lease_expired',
  'provider_not_installed',
  'provider_version_unsupported',
  'provider_login_missing',
  'provider_login_expired',
  'connector_not_connected',
  'connector_revoked',
  'definition_invalid',
  // An agent's working folder the device has not allowed it yet: its owner can allow it.
  'not_allowed_on_device',
  'repo_clone_failed',
  'crash_loop',
  'out_of_memory',
  'disk_full',
  'capacity_exceeded',
  'controller_offline',
  'internal',
  'forbidden',
  'invalid_credential',
  'enrollment_code_invalid',
  'operation_unsupported',
  'not_found',
  'validation_error',
  // The config an agent's host would read is over what it reads (1 MiB): not written.
  'config_too_large',
] as const;
export type ReasonCode = (typeof REASON_CODES)[number];

/** An enum as a receiver reads it: a value it does not know is `unknown`, not an error. */
function receivedEnum<const T extends readonly [string, ...string[]]>(values: T) {
  return z
    .string()
    .transform((value): T[number] | 'unknown' =>
      (values as readonly string[]).includes(value) ? (value as T[number]) : 'unknown'
    );
}

const id = z.string().min(1);
const time = z.string().min(1);
const revision = z.number().int().nonnegative();

export const errorEnvelopeSchema = z.object({
  error: z.object({
    code: z.string().min(1),
    message: z.string(),
    retryable: z.boolean(),
    retry_after_s: z.number().nonnegative().optional(),
  }),
});
export type ErrorEnvelope = z.infer<typeof errorEnvelopeSchema>;

export const platformSchema = z.object({
  os: z.string().min(1),
  arch: z.string().min(1),
  os_version: z.string(),
});
export type Platform = z.infer<typeof platformSchema>;

/** This machine, OS account and data folder, as `readDeviceId` derives it: a SHA-256 in hex. */
export const deviceIdSchema = z.string().regex(/^[0-9a-f]{64}$/);

// §1 Enrollment and authentication

export const enrollRequestSchema = z.object({
  proof: z.object({ kind: z.literal('enrollment_code'), code: z.string().min(1) }),
  controller: z.object({
    kind: z.literal('daemon'),
    name: z.string().min(1),
    /** What the machine is for, shown to its owner and their agents. */
    description: z.string().max(500).optional(),
    platform: platformSchema,
    version: z.string().min(1),
    /**
     * Which machine, OS account and data folder this is, so Switch takes over the device
     * it already was here rather than adding another. Left out when unknown.
     */
    device_id: deviceIdSchema.optional(),
  }),
  /** The key the provider logins its owner gives this machine are sealed to. */
  public_key: z.object({ alg: z.literal('X25519'), key: z.string().min(1) }).optional(),
});
export type EnrollRequest = z.infer<typeof enrollRequestSchema>;

export const enrollResponseSchema = z.object({
  controller_id: id,
  credential: id,
  /** Switch took over the device this install already was, with its agents. */
  adopted: z.boolean().optional(),
  /**
   * The workspace the enrollment code belonged to. A server from before it
   * leaves it out.
   */
  workspace: z.object({ id, name: z.string() }).optional(),
});
export type EnrollResponse = z.infer<typeof enrollResponseSchema>;

export const tokenRequestSchema = z.object({ credential: id });

export const tokenResponseSchema = z.object({
  access_token: id,
  expires_at: time,
  /** The controller's workspace. A server from before it leaves it out. */
  workspace: z.object({ id, name: z.string() }).optional(),
});
export type TokenResponse = z.infer<typeof tokenResponseSchema>;

export const credentialRotateResponseSchema = z.object({ credential: id });

/** Renaming this machine, or changing its description: either or both; `description: null` clears it. */
export const controllerInfoRequestSchema = z.object({
  name: z.string().min(1).max(200).optional(),
  description: z.string().max(500).nullable().optional(),
  /** Registered once, by a controller enrolled before it made a key. */
  public_key: z.object({ alg: z.literal('X25519'), key: z.string().min(1) }).optional(),
});
export type ControllerInfoChange = z.infer<typeof controllerInfoRequestSchema>;

/** The machine as its owner's list shows it, after the change; only what the controller reads. */
export const controllerInfoResponseSchema = z.object({
  id,
  name: z.string().min(1),
  description: z.string().nullable(),
});
export type ControllerInfo = z.infer<typeof controllerInfoResponseSchema>;

/** `GET .../provider-credentials/{provider}`: the login given to this machine, sealed to its key. */
export const sealedLoginResponseSchema = z.object({
  provider: z.string(),
  revision: z.number().int().positive(),
  sealed: sealedLoginSchema,
  /** The user who gave it. Absent from servers older than it. */
  sealed_by: z.string().min(1).optional(),
});
export type SealedLoginResponse = z.infer<typeof sealedLoginResponseSchema>;

/** A sealed login Switch kept for this machine: its new revision. */
export const keptLoginResponseSchema = z.object({ revision: z.number().int() });

// §2 Assignment (v1 definition)

export const agentDefinitionSchema = z.object({
  name: z.string().min(1),
  display_name: z.string().nullish(),
  icon_url: z.string().nullish(),
  /** Kept as a string so one agent with a provider this build does not know fails alone. */
  provider: z.string().min(1),
  model: z.string().nullable(),
  /**
   * The provider's advanced configuration, keyed by its field keys as Console
   * names them; unset fields are absent. Kept open here, so a field this build
   * does not know fails its own agent (`definitionProblem`) rather than the
   * whole assignment.
   */
  advanced_config: z.record(
    z.string().min(1),
    z.union([z.string(), z.number(), z.boolean(), z.array(z.string())])
  ),
  instructions: z.string(),
  /** Switch-managed skills (system & attached Library skills) installed only for Switch sessions. */
  skills: z
    .array(
      z.object({
        name: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/),
        content: z.string(),
        files: z
          .record(z.string(), z.string())
          .nullish()
          .transform((v) => (v && Object.keys(v).length > 0 ? v : undefined)),
      })
    )
    .optional(),
  auto_approve: z.boolean(),
  /** The provider's own automatic review. Absent from servers older than the setting. */
  auto_mode: z.boolean().default(false),
  directory: z.string().nullable(),
  /** `shared`: the agent host runs in this controller's process; `isolated`: in a process of its own. */
  isolation: receivedEnum(['shared', 'isolated']),
  /**
   * The agent's skills as pieces, named by digest, from a server that knows
   * this controller takes them (`skills.pieces`): the pool, with each piece's
   * raw size, and which are the agent's own. Sent in place of `skills`.
   */
  skill_index: z
    .object({
      skills: z.array(
        z.object({
          name: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/),
          digest: z.string().regex(/^[0-9a-f]{64}$/),
          bytes: z.number().int().nonnegative(),
        })
      ),
      own: z.array(z.number().int().nonnegative()),
      rooms: z.record(z.string().min(1), z.array(z.number().int().nonnegative())).optional(),
    })
    .optional(),
  /**
   * What the agent runs with in particular rooms in place of the above, by
   * room id: a model, advanced configuration merged over the agent's, and
   * instructions added to the agent's. Absent when it has none, and from
   * servers older than it.
   */
  room_settings: z
    .record(
      z.string().min(1),
      z.object({
        model: z.string().optional(),
        advanced_config: z
          .record(
            z.string().min(1),
            z.union([z.string(), z.number(), z.boolean(), z.array(z.string())])
          )
          .optional(),
        instructions: z.string().optional(),
      })
    )
    .optional(),
});
export type Isolation = 'shared' | 'isolated';
export type AgentDefinition = z.infer<typeof agentDefinitionSchema>;

export const agentAssignmentSchema = z.object({
  agent_id: id,
  /** The agent's owner. Absent from servers older than it. */
  owner_id: z.string().min(1).optional(),
  revision,
  desired_state: receivedEnum(['running', 'stopped']),
  definition: agentDefinitionSchema,
});
export type AgentAssignment = z.infer<typeof agentAssignmentSchema>;

export const assignmentSchema = z.object({
  revision,
  agents: z.array(agentAssignmentSchema),
});
export type Assignment = z.infer<typeof assignmentSchema>;

// §3 Status

export const PROCESS_STATES = [
  'pending',
  'starting',
  'running',
  'stopping',
  'stopped',
  'crashed',
  'failed',
] as const;
export type ProcessState = (typeof PROCESS_STATES)[number];

const reasonCode = z.enum(REASON_CODES);

export const providerStatusSchema = z.object({
  provider: z.string().refine(isProvider, { message: 'Not a provider this controller runs.' }),
  installed: z.boolean(),
  version: z.string().nullable(),
  /** `unconfirmed`: the CLI keeps a login where its check cannot read it (the OS keychain). */
  auth: z.enum(['ok', 'expired', 'missing', 'unconfirmed', 'unknown']),
  auth_source: z.enum(['local', 'sealed']).nullable(),
  checked_at: time,
  reason: reasonCode.optional(),
  /** Why no version was read from an installed CLI. */
  version_problem: z.string().max(300).optional(),
  /** Why the provider's login does not work, or a login given to the machine is not used, in so many words. */
  auth_problem: z.string().max(300).optional(),
  /** False when signing in with the provider's login command would not fix what `auth_problem` says. */
  login_helps: z.boolean().optional(),
  /**
   * Set where the login given to the machine (`auth_source` of `sealed`) is
   * the box's model login rather than the provider's own: the model
   * provider's id (`anthropic`, `amazon-bedrock`…), for "Uses the box's
   * Anthropic login". Absent otherwise, and from older controllers.
   */
  box_model_login: z.string().max(64).optional(),
});
export type ProviderStatus = z.infer<typeof providerStatusSchema>;

export const toolStatusSchema = z.object({
  tool: z.string().min(1),
  /** `unsupported`: Switch's helper for the tool does not run on this machine (GitHub's on Windows). */
  state: z.enum(['ok', 'missing', 'unauthenticated', 'unsupported', 'unknown']),
  reason: reasonCode.optional(),
});

export type ToolStatus = z.infer<typeof toolStatusSchema>;

export const agentStatusSchema = z
  .object({
    agent_id: id,
    applied_revision: revision.nullable(),
    process: z.enum(PROCESS_STATES),
    attached: z.boolean(),
    sessions: z.object({ active: z.number().int().nonnegative(), ids: z.array(z.string()) }),
    /**
     * Box only: the agent's sessions, `waking` while one is being started for
     * a message, `active` if one's host runs, `parked` if all are saved and
     * unloaded. Null when it has none, or nothing reported it.
     */
    session: z.enum(['active', 'waking', 'parked']).nullable().optional(),
    /**
     * Box only: room messages waiting for room in a full box, and since when
     * the oldest. Absent when none wait, and always on desktop and self-installed machines.
     */
    waiting_for_room: z
      .object({ count: z.number().int().positive(), oldest_since: time.nullable() })
      .optional(),
    restarts_10m: z.number().int().nonnegative(),
    oom_kills: z.number().int().nonnegative(),
    /** The absolute working directory the agent runs in, or null before one was resolved. */
    directory: z.string().min(1).nullable(),
    since: time,
    reason: reasonCode.optional(),
    detail: z.string().optional(),
    /**
     * Skills that didn't reach the agent, and why: a download or write that
     * keeps failing (the agent runs the skills it had), one too large for this
     * machine, or a launcher too old to take them. Absent when every skill did.
     */
    /** With `reason: config_too_large`: the largest part of the config it couldn't write. */
    config_too_large_part: z.enum(['instructions', 'rooms', 'skills']).optional(),
    skills_problem: z
      .array(
        z.object({
          code: z.enum([
            'too_large',
            'unreadable',
            'fetch_failed',
            'write_failed',
            'check_failed',
            'launcher_outdated',
            'host_outdated',
          ]),
          names: z.array(z.string()).max(64),
          /** The agent still runs the version it had of each: a newer one didn't arrive. */
          previous: z.literal(true).optional(),
        })
      )
      .optional(),
  })
  .refine(
    (status) => !['crashed', 'failed'].includes(status.process) || status.reason !== undefined,
    { message: 'A crashed or failed agent needs a reason.' }
  );
export type AgentStatus = z.infer<typeof agentStatusSchema>;

/**
 * Who moves this controller onto another release: itself, following the one
 * Switch names, or Switch Console, which runs it and replaces its bundle.
 */
export const updatedBySchema = z.enum(['self', 'console']);
export type UpdatedBy = z.infer<typeof updatedBySchema>;

export const statusReportSchema = z.object({
  seq: z.number().int().positive(),
  observed_at: time,
  controller: z.object({
    version: z.string().min(1),
    protocol: z.literal(PROTOCOL_VERSION),
    assignment_revision: revision,
    updated_by: updatedBySchema,
    /** When this controller process started; a new one tells Switch it restarted. */
    started_at: time.optional(),
    /** What it can do (`CONTROLLER_FEATURES`). */
    features: z
      .array(z.string().regex(CONTROLLER_FEATURE_PATTERN))
      .max(MAX_CONTROLLER_FEATURES)
      .optional(),
  }),
  machine: z.object({
    platform: platformSchema,
    disk_free_bytes: z.number().nonnegative(),
    disk_total_bytes: z.number().nonnegative(),
    /**
     * Box only: which disk the figures are, `workspace` when they are the
     * agents' own volume, `unknown` otherwise. Absent on desktop and self-installed machines.
     */
    disk_scope: z.enum(['workspace', 'unknown']).optional(),
    mem_free_bytes: z.number().nonnegative(),
    mem_total_bytes: z.number().nonnegative(),
    sessions_running: z.number().int().nonnegative(),
    sessions_max: z.number().int().nonnegative(),
    /** The absolute directory agents' workspaces are made in when nothing else names one. */
    workspaces_dir: z.string().min(1),
    /**
     * Box only: the box valve's isolated hosts connected to the hub, and how
     * many were proved and joined it. Absent where the valve is off.
     */
    valve_hosts: z.number().int().nonnegative().optional(),
    valve_hosts_joined: z.number().int().nonnegative().optional(),
    /**
     * Box only: the box valve's memory problem, `unprotected` when it has
     * never read the box's memory, `failing` while readings fail after good
     * ones. Absent when readings are fine or the valve is off.
     */
    valve_memory: z.enum(['unprotected', 'failing']).optional(),
    /**
     * Box only: the provider gateway's agents whose login it fronts, and calls
     * it refused since the controller started. Absent where it is off.
     */
    gateway_agents: z.number().int().nonnegative().optional(),
    gateway_refused: z.number().int().nonnegative().optional(),
    /** Box only, split test boxes: an operator may exec into the agents container. */
    operator_exec: z.boolean().optional(),
    /** Box only, since the controller started: sessions the box valve parked. Capped. */
    valve_parks: z.number().int().nonnegative().max(1_000_000).optional(),
    /** Box only: `/proc/meminfo`'s `AnonPages` and `Cached`, in bytes. */
    mem_anon_bytes: z.number().int().nonnegative().max(MEMINFO_MAX_BYTES).optional(),
    mem_cached_bytes: z.number().int().nonnegative().max(MEMINFO_MAX_BYTES).optional(),
    /**
     * Box only: how busy the box's processors were since the last report, as
     * a share (0-100) of those it sees, from `/proc/stat`. For charts only.
     */
    cpu_used_percent: z.number().min(0).max(100).optional(),
    /** Which machine, OS account and data folder this is (`readDeviceId`); left out when unknown. */
    device_id: deviceIdSchema.optional(),
  }),
  providers: z.array(providerStatusSchema),
  tools: z.array(toolStatusSchema),
  agents: z.array(agentStatusSchema),
  /** Why this controller does not run the release Switch names, when it does not. */
  update: z
    .object({
      target: z.string().min(1),
      state: z.enum(['waiting_idle', 'failed', 'restart_needed']),
      problem: z.string().max(500).optional(),
    })
    .optional(),
});
export type StatusReport = z.infer<typeof statusReportSchema>;

export const statusResponseSchema = z.object({
  assignment_revision: revision,
  report_within_s: z.number().int().positive(),
  /**
   * The release Switch wants this controller to run, or null/absent for none.
   * Kept unread here so a malformed one cannot fail the whole response:
   * `readControllerRelease` reads it.
   */
  controller_release: z.unknown().optional(),
  /**
   * The deployment's flags a controller acts on itself, each on or off; absent
   * from older servers. Kept unread here, as `controller_release` is:
   * `grokBuildFrom` reads it.
   */
  feature_flags: z.unknown().optional(),
  /**
   * The providers the server's feature flags offer: a box offers a flagged
   * provider only once this names it (`offeredOnBox`). Absent from a server
   * that predates it, and read as absent when malformed, so it cannot fail
   * the whole response.
   */
  offered_providers: z.array(z.string().max(100)).max(200).optional().catch(undefined),
});
export type StatusResponse = z.infer<typeof statusResponseSchema>;

/**
 * Whether a status answer's `feature_flags` turns `grok_build` on, which makes
 * the `cursor` provider Grok Build on this machine. Anything else, a server
 * that does not send it among them, is off.
 */
export function grokBuildFrom(flags: unknown): boolean {
  return (
    typeof flags === 'object' &&
    flags !== null &&
    (flags as Record<string, unknown>)[GROK_BUILD_FLAG] === true
  );
}

// §4 Operations

export const operationSchema = z.object({
  id,
  /** A string, not an enum: a kind this build does not run is answered `operation_unsupported`. */
  kind: z.string().min(1),
  agent_id: z.string().min(1).nullable(),
  params: z.record(z.string(), z.unknown()),
  created_at: time,
  lease_expires_at: time.nullish(),
});
export type Operation = z.infer<typeof operationSchema>;

export const operationListSchema = z.object({ operations: z.array(operationSchema) });

export const operationProgressSchema = z.object({
  message: z.string(),
  /** A browser sign-in's page, a code to type there, and whether one is pasted back. */
  sign_in: z
    .object({
      url: z.string(),
      user_code: z.string().optional(),
      needs_code: z.boolean(),
    })
    .optional(),
});
export type OperationProgress = z.infer<typeof operationProgressSchema>;

/** What the owner sent the operation since its last progress, answered once (200; else 204). */
export const operationProgressAnswerSchema = z.object({
  input: z.object({ code: z.string().min(1) }),
});

export const operationResultSchema = z.discriminatedUnion('outcome', [
  z.object({
    outcome: z.literal('succeeded'),
    output: z.record(z.string(), z.unknown()).optional(),
  }),
  z.object({
    outcome: z.literal('failed'),
    error: z.object({ code: z.string().min(1), message: z.string() }),
  }),
]);
export type OperationResult = z.infer<typeof operationResultSchema>;

// §6 The controller stream (step 10, option B): one stream per controller,
// carrying every bound agent's events beside the management nudges.

const sequence = z.number().int().nonnegative();
const rooms = z.array(z.string().min(1));

/** Where to resume one agent: after this sequence, or from Core's head. */
export const agentCursorSchema = z.union([sequence, z.literal('head')]);
export type AgentCursor = z.infer<typeof agentCursorSchema>;

/**
 * For each bound agent with at least one session working in a room here, those
 * rooms. The whole current map every time: Core replaces what it held.
 */
export const controllerConnectionRequestSchema = z.object({
  client: z.string().min(1),
  client_version: z.string().min(1),
  cursors: z.record(z.string().min(1), agentCursorSchema),
});
export type ControllerConnectionRequest = z.infer<typeof controllerConnectionRequestSchema>;

export const controllerConnectionResponseSchema = z.object({
  connection_id: id,
  generation: z.number().int(),
  heartbeat_interval_s: z.number().positive(),
  /** The agents bound to this controller; each is attached on the stream with `agent.attached`. */
  agents: z.array(id),
});
export type ControllerConnection = z.infer<typeof controllerConnectionResponseSchema>;

/** The controller's answer to each `ping`: its beat, with how far each agent's host has read. */
export const controllerPongSchema = z.object({
  type: z.literal('pong'),
  cursors: z.record(z.string().min(1), sequence),
});
export type ControllerPong = z.infer<typeof controllerPongSchema>;

/** The stream's first frame. */
export const connectionStateSchema = z.object({
  controller_id: id,
  assignment_revision: revision,
  report_within_s: z.number().int().positive(),
  /**
   * How often to report while this socket is attached and nothing changed, once a report
   * taken `report_within_s` after it attached went out; absent from a server from before it.
   */
  attached_report_within_s: z.number().int().positive().optional(),
  connection_id: id,
  generation: z.number().int(),
  heartbeat_interval_s: z.number().positive(),
  /** The socket takes the agents' operations as calls; absent from a server from before them. */
  calls: z.object({ max_in_flight: z.number().int().positive() }).optional(),
});
export type ConnectionState = z.infer<typeof connectionStateSchema>;

/** A call's answer: the status and body the operation's HTTP route would have answered with. */
export const callResultSchema = z.object({
  id: z.union([z.string(), z.number().int()]),
  status: z.number().int(),
  body: z.unknown(),
});
export type CallResult = z.infer<typeof callResultSchema>;

/** The stream ends; `taken_over` is terminal, anything else is recovered by opening again. */
export const evictedSchema = z.object({ code: z.string().min(1), reason: z.string() });
export type Evicted = z.infer<typeof evictedSchema>;

/**
 * The agent-protocol payloads (`event`, `command`, `outcome`) are relayed to
 * the agent's own watcher as they came, so fields this build does not know
 * are kept (`looseObject`) rather than dropped: the watcher is their
 * receiver, not the controller.
 */
export const agentEventFrameSchema = z.object({
  agent_id: id,
  seq: sequence.positive(),
  event: z.looseObject({
    type: z.string().min(1),
    room_id: id,
    payload: z.record(z.string(), z.unknown()),
  }),
});
export type AgentEventFrame = z.infer<typeof agentEventFrameSchema>;

export const agentGapFrameSchema = z.looseObject({
  agent_id: id,
  from_sequence: sequence,
  resumed_at: sequence.optional(),
  rooms: rooms.optional(),
  all_rooms: z.boolean().optional(),
  reason: z.string(),
});
export type AgentGapFrame = z.infer<typeof agentGapFrameSchema>;

/**
 * A room control (`!reset`, `!compact`, `!interrupt`, a Stop press) for
 * whichever session works in `room_id`. Core no longer knows the session
 * (`command.sessionId` is null); the controller does, from the placements
 * its watcher states.
 */
export const agentSessionCommandFrameSchema = z.object({
  agent_id: id,
  room_id: id.nullable(),
  command: z.looseObject({ commandId: z.string().min(1) }),
});
export type AgentSessionCommandFrame = z.infer<typeof agentSessionCommandFrameSchema>;

export const agentWarmFrameSchema = z.object({ agent_id: id, room_id: id });
export type AgentWarmFrame = z.infer<typeof agentWarmFrameSchema>;

export const agentApprovalOutcomeFrameSchema = z.object({
  agent_id: id,
  outcome: z.looseObject({
    session_id: id,
    request_id: id,
    state: z.enum(['answered', 'expired']),
  }),
});
export type AgentApprovalOutcomeFrame = z.infer<typeof agentApprovalOutcomeFrameSchema>;

export const agentAttachedFrameSchema = z.object({ agent_id: id, from_seq: sequence, rooms });
export type AgentAttachedFrame = z.infer<typeof agentAttachedFrameSchema>;

export const agentDetachedFrameSchema = z.object({
  agent_id: id,
  reason: receivedEnum(['unassigned', 'deleted']),
});
export type AgentDetachedFrame = z.infer<typeof agentDetachedFrameSchema>;

export const agentRoomsFrameSchema = z.object({ agent_id: id, rooms });
export type AgentRoomsFrame = z.infer<typeof agentRoomsFrameSchema>;

export const assignmentChangedSchema = z.object({ revision });

export const operationPendingSchema = z.object({
  operation_id: id,
  kind: z.string().min(1),
  agent_id: z.string().min(1).nullable(),
});
export type OperationPending = z.infer<typeof operationPendingSchema>;

export const credentialRevokedSchema = z.object({});
