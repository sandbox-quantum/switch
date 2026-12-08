import { z } from 'zod';

/** A grant giving an agent access to its owner's connection to a service. */
export const serviceGrantSchema = z.object({
  service: z.string(),
  name: z.string(),
  access: z.enum(['read', 'write']),
  resources: z.record(z.string(), z.unknown()),
  /** What the grant lets the agent do, in a sentence. */
  summary: z.string(),
  /**
   * The grant was made for another account than the one connected now, so it
   * gives no access until it is made again. An older server leaves it out.
   */
  account_changed: z.boolean().optional(),
  /**
   * How much of what a GitHub grant chose its App reaches, as Switch last
   * checked; null where it has not checked. An older server leaves it out.
   */
  reach: z
    .object({
      state: z.enum(['ok', 'partial', 'no_access']),
      repositories: z.array(z.object({ id: z.number(), state: z.enum(['ok', 'missing']) })),
    })
    .nullable()
    .optional(),
});
export type ServiceGrant = z.infer<typeof serviceGrantSchema>;

export const serviceGrantsSchema = z.object({
  grants: z.array(serviceGrantSchema),
  /** Whether anyone can address the agent, and so use its grants. */
  addressing_open: z.boolean(),
});
export type ServiceGrants = z.infer<typeof serviceGrantsSchema>;

/** What a grant change can leave behind: access already handed out, usable for a while. */
export const serviceGrantWarningSchema = z.object({ warning: z.string().nullable() });
