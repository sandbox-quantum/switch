import { z } from 'zod';

const machineCapacitySchema = z
  .object({
    total_bytes: z.number().int().nonnegative(),
    available_bytes: z.number().int().nonnegative(),
  })
  .nullable();

/** A cloud device's version, and the update the owner asked for, as far as it has gone. */
export const cloudVersionSchema = z.object({
  current: z.string().nullable(),
  target: z.string().nullable(),
  up_to_date: z.boolean().optional(),
  on_hold: z.boolean().optional(),
  held_back: z.boolean().optional(),
  update_available: z.boolean(),
  can_update: z.boolean(),
  busy_agents: z.number().int().nonnegative(),
  update: z
    .object({
      target: z.string().nullable().optional(),
      mode: z.enum(['when_idle', 'now']),
      state: z.enum([
        'waiting',
        'still_busy',
        'restarting',
        'starting',
        'ready_on_wake',
        'done',
        'failed',
      ]),
      started_at: z.string(),
      wait_until: z.string().nullable(),
      error: z.string().nullable(),
      downgraded: z.boolean().optional(),
      late_reply: z.boolean().optional(),
      was_asleep: z.boolean().optional(),
    })
    .nullable()
    // A state or mode a newer server adds reads as no update shown, never as
    // a machines list that won't load.
    .catch(null),
});

/** What the update route takes, checked before it leaves for the server. */
export const cloudUpdateRequestSchema = z.object({
  mode: z.enum(['when_idle', 'now']),
  seen_busy: z.boolean(),
  keep_waiting: z.boolean().optional(),
  target: z.string().max(32).nullable().optional(),
});

/**
 * The owner's cloud machine. It runs the agent controller, and its agents are
 * managed agents placed on `controller_id` (null until it has enrolled).
 * `sleeping` is Core's reading of desired `stopped` for `idle`; `disk` and
 * `memory` come from the machine's last heartbeat.
 */
export const cloudMachineSchema = z.object({
  machine_id: z.string(),
  state: z.enum([
    'queued',
    'provisioning',
    'ready',
    'stopping',
    'stopped',
    'error',
    'retained',
    'deleting',
    'deleted',
  ]),
  desired_state: z.enum(['running', 'stopped', 'retained', 'deleted']),
  stop_reason: z.enum(['idle', 'owner']).nullable(),
  /** Absent from servers that predate the administrator's stop. */
  stopped_by_admin: z.boolean().default(false),
  sleeping: z.boolean(),
  revision: z.number().int().positive(),
  instance_type: z.string().nullable(),
  error: z.string().nullable(),
  error_code: z.string().nullable(),
  retain_until: z.string().nullable(),
  heartbeat_at: z.string().nullable(),
  disk: machineCapacitySchema,
  memory: machineCapacitySchema,
  agents: z.array(z.string()),
  controller_id: z.string().nullable(),
  /** `box` for a Switch Cloud box (v2); absent from servers without a box cluster. */
  backend: z.enum(['vm', 'box']).optional(),
  /**
   * A box still starting: `since` is when its start began (null when the
   * server keeps no clock for it), `waiting_for_room` while it waits for room
   * in Switch Cloud. Null when it is not starting; absent from servers without
   * a box cluster.
   */
  start: z
    .object({
      kind: z.string(),
      since: z.string().nullable(),
      waiting_for_room: z.boolean(),
      from_pool: z.boolean().optional(),
    })
    .nullable()
    .optional(),
  /**
   * Its version and any update the owner asked for; absent from servers from
   * before a cloud device could be updated on request.
   */
  version: cloudVersionSchema.optional(),
});
export type CloudMachine = z.infer<typeof cloudMachineSchema>;
