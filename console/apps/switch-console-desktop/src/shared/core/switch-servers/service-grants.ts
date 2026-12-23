import { z } from 'zod';

/** One repository a GitHub grant chose, as Switch last checked it with GitHub. */
export const grantRepositorySchema = z.object({
  id: z.number(),
  /** Null where GitHub no longer shows it to the grant's owner. */
  name: z.string().nullable(),
  state: z.enum(['ok', 'missing']),
  /** Why a missing one is missing (`not_in_installation`, `sso_hidden`, …); null for one reached. */
  reason: z.string().nullable(),
  /** The page on GitHub where a missing one is fixed; null where there is none. */
  fix_url: z.string().nullable(),
});
export type GrantRepository = z.infer<typeof grantRepositorySchema>;

/** How much of what a GitHub grant chose its App reaches. */
export const grantReachSchema = z.object({
  state: z.enum(['ok', 'partial', 'no_access']),
  checked_at: z.string(),
  repositories: z.array(grantRepositorySchema),
});
export type GrantReach = z.infer<typeof grantReachSchema>;

/**
 * A permission a grant's level asks for that its last token got less of
 * (`given`) or none of (null), and who can change that (GitHub's Issues).
 */
export const withheldPermissionSchema = z.object({
  permission: z.string(),
  level: z.enum(['read', 'write']),
  given: z.enum(['read', 'write']).nullable(),
  missing_from: z.enum(['app', 'installation']).nullable().optional(),
  account: z.string().nullable().optional(),
  url: z.string().nullable().optional(),
});

/** A grant giving an agent access to its owner's connection to a service. */
export const serviceGrantSchema = z.object({
  service: z.string(),
  name: z.string(),
  access: z.enum(['read', 'write']),
  resources: z.record(z.string(), z.unknown()),
  /** What the grant lets the agent do, in a sentence. */
  summary: z.string(),
  /** Destructive tool policy for write grants (`off` | `allow`); legacy `ask` maps to `off`. */
  destructive_mode: z
    .enum(['off', 'ask', 'allow'])
    .transform((mode): 'off' | 'allow' => (mode === 'allow' ? 'allow' : 'off'))
    .optional(),
  /** Destructive tool names explicitly confirmed under `allow`; absent from older servers. */
  allowed_destructive_tools: z.array(z.string()).optional(),
  /**
   * The grant was made for another account than the one connected now, so it
   * gives no access until it is made again. An older server leaves it out.
   */
  account_changed: z.boolean().optional(),
  /**
   * How much of what a GitHub grant chose its App reaches, as Switch last
   * checked; null where it has not checked. An older server leaves it out.
   */
  reach: grantReachSchema.nullable().optional(),
  /**
   * What the grant's last token was made without, and who can change that.
   * An older server leaves it out.
   */
  withheld_permissions: z.array(withheldPermissionSchema).optional(),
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
