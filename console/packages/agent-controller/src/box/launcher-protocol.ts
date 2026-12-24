import { SKILL_PIECE_MAX_BYTES } from '@switch-console/agent-providers';
import { z } from 'zod';
import { KEPT_LOGIN_PROVIDERS } from './kept-logins';

/**
 * The socket between the controller (uid 2001, the only one holding secrets)
 * and the launcher (uid 2000, pid 1 of the agents container), for boxes where
 * the controller runs as its own user.
 *
 * The launcher runs as the same user as the agents' tools, so everything it
 * sends is untrusted: each line is one JSON message of a fixed kind, checked
 * against a strict shape with a size cap, carrying ids and numbers only. The
 * controller acts on agent ids and numbers from it, never a path, a pid or a
 * file name. The controller's orders carry nothing a tool could
 * use beyond its own agent: never the controller's credential, the gateway
 * token or the marker key. The one login they carry is Cursor's or
 * Antigravity's (`keep-login`), which those CLIs read only from the agents'
 * home.
 */

/** The longest report line the controller reads from the launcher. */
export const LAUNCHER_LINE_MAX = 256 * 1024;
/** The most skills a launch carries, and the largest each may be: Core's own limits. */
export const LAUNCH_SKILLS_MAX = 16;
export const LAUNCH_SKILL_BYTES = 64 * 1024;
/**
 * The longest order line the launcher reads: a launch, with its template and
 * its skills at their limits, is the largest. Orders come from the controller,
 * the trusted side; the launcher's reports keep the smaller cap.
 */
export const LAUNCHER_ORDER_LINE_MAX = 2 * 1024 * 1024;
/**
 * What a launcher can do beyond the protocol's first version, as it names it
 * in the `features` line it sends right after its `hello`. A launcher sends
 * only what it knows; a controller ignores a name it doesn't know, and treats
 * a launcher that sends no `features` line as having none.
 *
 * `skill-pieces`: takes skills as pieces (`skills-present`, `skill-piece`,
 * `skills-prune`, `skills-index`), its agent hosts read the index beside the
 * config, and it answers an `observe` asked with `extras`. Without it, skills
 * go inline in the launch's template, and `observe` is asked plainly.
 *
 * `launch-reasons`: a launch asked with `reasons` that fails says why with one
 * of the launch codes (`LAUNCH_REPLY_CODES`) rather than a bare `failed`.
 * Without it the controller never asks, so an older controller never gets a
 * code it would refuse the reply for.
 */
export const LAUNCHER_FEATURES = ['skill-pieces', 'launch-reasons'] as const;
export type LauncherFeature = (typeof LAUNCHER_FEATURES)[number];

/** Whether the connected launcher named `launch-reasons` in its `features` line. */
export function launcherGivesLaunchReasons(
  features: ReadonlySet<string> | null | undefined
): boolean {
  return features?.has('launch-reasons') === true;
}

/** Whether the connected launcher named `skill-pieces` in its `features` line. */
export function launcherTakesPieces(features: ReadonlySet<string> | null | undefined): boolean {
  return features?.has('skill-pieces') === true;
}

const agentId = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
const requestId = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
const launchId = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
/** A host ticket: 128 random bits, as hex. */
const ticket = z.string().regex(/^[0-9a-f]{32}$/);
/** One launch's owner marker: an HMAC, as hex (the key never crosses). */
const marker = z.string().regex(/^[0-9a-f]{64}$/);
const bytes = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
const skillName = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/);
const pieceDigest = z.string().regex(/^[0-9a-f]{64}$/);
const count = z.number().int().nonnegative().max(1_000_000);

// -- The controller's orders -------------------------------------------------

export const launcherOrderSchema = z.discriminatedUnion('kind', [
  z
    .object({
      kind: z.literal('launch'),
      id: requestId,
      agentId,
      launchId,
      /** The shared-host configuration, as the controller builds it; checked again by the launcher's own schema. */
      template: z.record(z.string(), z.unknown()),
      marker,
      ticket,
      /** The agent's relay credentials: per agent, issued by the controller. */
      credentials: z
        .object({
          endpoint: z.string().max(512),
          token: z.string().max(512),
          hub: z.string().max(512),
          /** The controller that opens the agent's secrets over the hub: its id, never a key. */
          controllerId: z.string().min(1).max(512).optional(),
        })
        .strict(),
      /** The working directory to make before starting, when it is inside the workspaces folder. */
      directory: z.string().min(1).max(4096).optional(),
      /**
       * The definition's skills, written by the launcher into the agent's own
       * folder (`<directory>/.switch/skills/<name>/SKILL.md`), where the agent
       * reads them: the controller can't reach the agents' volume.
       */
      skills: z
        .array(
          z
            .object({
              name: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/),
              content: z
                .string()
                .refine((value) => Buffer.byteLength(value, 'utf8') <= LAUNCH_SKILL_BYTES),
            })
            .strict()
        )
        .max(LAUNCH_SKILLS_MAX)
        .optional(),
      restart: z.boolean(),
      replaceIdentity: z.boolean(),
      clearTakenOver: z.boolean(),
      /**
       * Say why a failed launch failed, with a launch code. Sent only to a
       * launcher that named `launch-reasons`: an older one refuses the field.
       */
      reasons: z.literal(true).optional(),
    })
    .strict(),
  z
    .object({
      kind: z.literal('stop'),
      id: requestId,
      agentId,
      wait: z.boolean(),
      asked: z.boolean(),
    })
    .strict(),
  /**
   * `extras`: also say what is wrong with the agent's saved config and its
   * skill index (`configProblem`, `skillIndex`). Asked only of a launcher
   * that named `skill-pieces` (`launcherTakesPieces`), so an older one
   * never sees the field, and a newer launcher never sends a controller
   * fields it didn't ask for.
   */
  z
    .object({
      kind: z.literal('observe'),
      id: requestId,
      agentId,
      extras: z.literal(true).optional(),
    })
    .strict(),
  /** A resting agent's leftovers, ended with proof: the launcher signals only processes it proves the agent's. */
  z.object({ kind: z.literal('sweep'), id: requestId, agentId }).strict(),
  /** Start the session a message to `roomId` would start, through the host's control port. */
  z
    .object({ kind: z.literal('warm'), id: requestId, agentId, roomId: z.string().min(1).max(255) })
    .strict(),
  /**
   * A provider sign-in check, run in the agents container: the CLI with the
   * gateway's probe environment (a short-lived probe token, never a login).
   */
  z
    .object({
      kind: z.literal('probe'),
      id: requestId,
      provider: z.string().regex(/^[a-z][a-z0-9_-]{0,31}$/),
      binaryPath: z.string().min(1).max(4096),
      env: z.record(z.string().regex(/^[A-Z][A-Z0-9_]{0,127}$/), z.string().max(4096)),
      /** Also try the login with one real request (`ProbeOptions`). */
      verify: z.literal(true).optional(),
    })
    .strict(),
  /**
   * The controller's settings, sent after every hello. `operatorExec`: on a
   * box its template marks as a test box only, an operator's exec (a parent-
   * pid-0 tree) is left running, counted to the box, instead of ended.
   */
  z.object({ kind: z.literal('settings'), id: requestId, operatorExec: z.boolean() }).strict(),
  /**
   * The agents' disk: free and total bytes of the launcher's data folder (the
   * agents' volume), which the controller's container doesn't mount, so only
   * the launcher can measure it. Numbers only come back.
   */
  z.object({ kind: z.literal('disk'), id: requestId }).strict(),
  /** A fresh ticket for a living host to reconnect with, pushed over its control channel. */
  z.object({ kind: z.literal('ticket'), id: requestId, agentId, launchId, ticket }).strict(),
  /**
   * A Cursor or Antigravity browser sign-in's login files, put in the agents'
   * home where their CLI reads them (`kept-logins.ts`). The one order that
   * carries a login into the agents container, on purpose: those CLIs read a
   * login nowhere else. Only their known files, by their path in the home.
   */
  z
    .object({
      kind: z.literal('keep-login'),
      id: requestId,
      provider: z.enum(KEPT_LOGIN_PROVIDERS),
      files: z.record(z.string().max(128), z.string().max(64 * 1024)),
    })
    .strict(),
  /**
   * Which of an agent's skill pieces the agents' volume holds intact, of
   * `refs` (`verifiedPieces`): a damaged one is deleted. Answered in `present`.
   */
  z
    .object({
      kind: z.literal('skills-present'),
      id: requestId,
      agentId,
      refs: z.array(z.object({ name: skillName, digest: pieceDigest }).strict()).max(4096),
    })
    .strict(),
  /**
   * One skill piece, written into the agent's folder on the agents' volume
   * (`writePiece`) once its bytes match its digest. Base64, so nothing in it
   * is escaped again on this line; at most one piece's worth.
   */
  z
    .object({
      kind: z.literal('skill-piece'),
      id: requestId,
      agentId,
      name: skillName,
      digest: pieceDigest,
      files: z
        .array(
          z
            .object({
              path: z.string().min(1).max(512),
              bytes: z.string().max(Math.ceil(SKILL_PIECE_MAX_BYTES / 3) * 4 + 4),
            })
            .strict()
        )
        .max(129),
    })
    .strict(),
  /**
   * The index the agent's config was last written with (`skill-index.json`
   * beside it), answered in `index`; none when there is no such file.
   */
  z
    .object({
      kind: z.literal('skills-index'),
      id: requestId,
      agentId,
    })
    .strict(),
  /** Deletes the agent's pieces `keep` doesn't name. */
  z
    .object({
      kind: z.literal('skills-prune'),
      id: requestId,
      agentId,
      keep: z.array(pieceDigest).max(4096),
    })
    .strict(),
  /**
   * Signs Cursor or Antigravity out on the box: their login files, as
   * `keep-login` put them, are removed from the agents' home.
   */
  z
    .object({
      kind: z.literal('forget-login'),
      id: requestId,
      provider: z.enum(KEPT_LOGIN_PROVIDERS),
    })
    .strict(),
]);
export type LauncherOrder = z.infer<typeof launcherOrderSchema>;

// -- What the launcher reports -----------------------------------------------

/**
 * Why a host isn't running, as `observe` says it: a fixed code, never the
 * host's own words, which come from the agents' side. The
 * controller turns each into a fixed line of its own for status; an unknown
 * one counts as `other`.
 */
export const HOST_FAILURES = [
  'credentials_rejected',
  'provider_missing',
  'host_failed',
  'other',
] as const;
export type HostFailure = (typeof HOST_FAILURES)[number];

/** The launcher's reading of a host's failure message, as a code. */
export function hostFailureCode(message: string): HostFailure {
  if (/rejected the agent credentials|credentials belong to a different agent/i.test(message))
    return 'credentials_rejected';
  if (/executable is missing|not found on this machine|ENOENT/i.test(message))
    return 'provider_missing';
  return 'host_failed';
}

/** What `hello` may carry as its version and bundle name, so either is safe to log. */
const SAFE_LABEL = /^[A-Za-z0-9._+-]{1,64}$/;

/**
 * Every reason a reply can give for not doing an order. The launcher gives
 * all but `launcher_lost` and `timed_out`, which the controller's link makes
 * itself.
 */
export const REPLY_CODES = [
  'bad_template', // a launch's template failed the launcher's own schema
  'bad_directory', // a launch's working directory is outside the agents' folders
  'unknown_agent', // an order for an agent the launcher hasn't launched
  'failed', // the order was understood but could not be done
  'launcher_lost', // the controller's link: no launcher connected
  'timed_out', // the controller's link: no answer in time
  // Why a launch asked with `reasons` failed (`LAUNCH_REPLY_CODES`):
  'host_identity_changed', // the agent's saved config names another session or agent
  'launch_failed', // anything else; the launcher's log says which step
] as const;
export type ReplyCode = (typeof REPLY_CODES)[number];

/** The codes only a launch asked with `reasons` replies with. */
export const LAUNCH_REPLY_CODES = [
  'host_identity_changed',
  'launch_failed',
] as const satisfies readonly ReplyCode[];
export type LaunchReplyCode = (typeof LAUNCH_REPLY_CODES)[number];

export const launcherReportSchema = z.discriminatedUnion('kind', [
  z
    .object({
      kind: z.literal('hello'),
      /** Safe to log: letters, digits and `._+-` only. */
      version: z.string().regex(SAFE_LABEL),
      /** The shared-host bundle's file name (never a path), safe to log. */
      bundle: z.string().regex(SAFE_LABEL),
      /** Fresh each time the agents container starts: a new one means every host is gone. */
      bootId: z.string().regex(/^[0-9a-f]{32}$/),
    })
    .strict(),
  /**
   * Sent right after `hello`, in the same write, by a launcher that has
   * features (`LAUNCHER_FEATURES`). A separate line, not a field of `hello`:
   * a controller from before it reads `hello` strictly, and so refuses only
   * this line (logged once per connection) and still takes the launcher.
   * Unknown names are allowed, so a newer launcher can name more.
   */
  z
    .object({
      kind: z.literal('features'),
      features: z.array(z.string().regex(/^[a-z0-9][a-z0-9-]{0,63}$/)).max(64),
    })
    .strict(),
  z
    .object({
      kind: z.literal('reply'),
      id: requestId,
      ok: z.boolean(),
      /** A fixed reason code when not ok; never free text. A new code is a reviewed change here. */
      code: z.enum(REPLY_CODES).optional(),
      /** `observe`'s answer; the controller checks it against its own observation schema. */
      observation: z.record(z.string(), z.unknown()).optional(),
      /** `end`/`sweep`: how many processes were signalled, gone, or not proven. */
      counts: z
        .object({ signalled: count, gone: count, notProven: count, disputed: count, left: count })
        .strict()
        .optional(),
      /** `probe`: the provider's answer, checked again by the controller's own schema. */
      readiness: z.record(z.string(), z.unknown()).optional(),
      /** `disk`: the agents' volume, in bytes. */
      disk: z.object({ free: bytes, total: bytes }).strict().optional(),
      /** `skills-present`: the digests held intact. */
      present: z.array(pieceDigest).max(4096).optional(),
      /** `skills-index`: what the agent's config was last written with; checked again by the controller. */
      index: z.record(z.string(), z.unknown()).optional(),
    })
    .strict(),
  z
    .object({
      kind: z.literal('measure'),
      /** The launcher's clock, ms; the controller times silence by its own. */
      at: bytes,
      agents: z.record(
        agentId,
        z
          .object({
            bytes,
            processes: count,
            /** Bytes in processes carrying the agent's marker but not first seen under its tree (C8). */
            disputedBytes: bytes,
          })
          .strict()
      ),
      /**
       * Processes that are no agent's (no first sight, no current marker):
       * counted to the box, and ended once seen in two scans in a row.
       */
      strangers: z.object({ processes: count, bytes, ended: count }).strict().optional(),
      /** Test boxes with operator exec on: the operator's exec trees, counted to the box. */
      operator: z.object({ processes: count, bytes }).strict().optional(),
    })
    .strict(),
  z
    .object({
      kind: z.literal('exited'),
      agentId,
      launchId,
      /**
       * Why it is gone: `gone` by itself; `unconfirmed`, ended because it never
       * confirmed its push key in 5 s; `wrong_port`, ended because its control
       * port wasn't its own. The last two count as an unknown ticket.
       */
      reason: z.enum(['gone', 'unconfirmed', 'wrong_port']).optional(),
    })
    .strict(),
]);
export type LauncherReport = z.infer<typeof launcherReportSchema>;

/** Why a line was refused: fixed codes, for a log line that carries no text from the line. */
export type LineRefusal = 'too_long' | 'not_json' | 'bad_shape';

/**
 * Splits a byte stream into newline-delimited messages and checks each against
 * `schema`. A line past `LAUNCHER_LINE_MAX` is dropped up to its newline, never
 * held whole; a refused line costs only itself. What is refused is reported as
 * a code, so a log line never repeats anything the other side wrote.
 */
export class LineReader<T> {
  private parts: Buffer[] = [];
  private held = 0;
  private skipping = false;

  constructor(
    private readonly schema: z.ZodType<T>,
    private readonly onMessage: (message: T) => void,
    private readonly onRefused: (reason: LineRefusal) => void,
    private readonly maxLine = LAUNCHER_LINE_MAX
  ) {}

  feed(chunk: Buffer): void {
    let start = 0;
    for (let at = chunk.indexOf(0x0a, start); at >= 0; at = chunk.indexOf(0x0a, start)) {
      this.take(chunk.subarray(start, at));
      this.finish();
      start = at + 1;
    }
    if (start < chunk.length) this.take(chunk.subarray(start));
  }

  private take(piece: Buffer): void {
    if (this.skipping) return;
    if (this.held + piece.length > this.maxLine) {
      this.parts = [];
      this.held = 0;
      this.skipping = true;
      this.onRefused('too_long');
      return;
    }
    this.parts.push(piece);
    this.held += piece.length;
  }

  private finish(): void {
    if (this.skipping) {
      this.skipping = false;
      return;
    }
    const line = Buffer.concat(this.parts, this.held).toString('utf8');
    this.parts = [];
    this.held = 0;
    if (line.trim() === '') return;
    let value: unknown;
    try {
      value = JSON.parse(line);
    } catch {
      this.onRefused('not_json');
      return;
    }
    const parsed = this.schema.safeParse(value);
    if (parsed.success) this.onMessage(parsed.data);
    else this.onRefused('bad_shape');
  }
}

/** One message as a line to write. */
export function encodeLine(message: LauncherOrder | LauncherReport): string {
  return `${JSON.stringify(message)}\n`;
}
