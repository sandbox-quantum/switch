import { z } from 'zod';

/**
 * The gateway's sign-in surface (`/auth/...`), which the server keeps
 * backward-compatible for good. Only the fields a client app needs are read;
 * the rest of each answer is ignored.
 */

export const authConfigSchema = z
  .object({
    password_login_enabled: z.boolean(),
    oidc_enabled: z.boolean(),
    oidc_provider_label: z.string().nullable(),
    oidc_login_options: z.array(z.object({ id: z.string(), label: z.string() })),
    /** Absent from a server older than client apps: single sign-on then always lands on the dashboard. */
    client_app_urls: z.array(z.string()).optional(),
  })
  .transform((raw) => ({
    passwordLogin: raw.password_login_enabled,
    oidc: raw.oidc_enabled,
    oidcLabel: raw.oidc_provider_label,
    oidcOptions: raw.oidc_login_options,
    clientAppUrls: raw.client_app_urls ?? [],
  }));
/** Which ways of signing in the server offers. */
export type AuthConfig = z.infer<typeof authConfigSchema>;

const workspaceSchema = z
  .object({ id: z.string(), slug: z.string(), name: z.string(), role: z.string() })
  .transform((raw) => ({ id: raw.id, slug: raw.slug, name: raw.name, role: raw.role }));
export type Workspace = z.infer<typeof workspaceSchema>;

export const sessionStateSchema = z
  .object({
    user: z.object({ id: z.string(), name: z.string(), email: z.string() }),
    tenant: workspaceSchema.nullable(),
    tenants: z.array(workspaceSchema),
    state: z.enum(['ready', 'needs_selection', 'needs_workspace']),
  })
  .transform((raw) => ({
    user: raw.user,
    workspace: raw.tenant,
    workspaces: raw.tenants,
    state: raw.state,
  }));

/**
 * Who is signed in and which workspace the session is in. `state` is
 * `ready` when a workspace is selected (`workspace`), `needs_selection` when
 * the person belongs to several and none is chosen, `needs_workspace` when
 * they belong to none.
 */
export type SessionState = z.infer<typeof sessionStateSchema>;
