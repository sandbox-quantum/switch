import { z } from 'zod';

/** An agent of the workspace, as `GET /agents` lists it; only what a client app needs. */
export const directoryAgentSchema = z
  .object({
    id: z.string(),
    name: z.string(),
    display_name: z.string().nullable().optional(),
    icon_url: z.string().nullable().optional(),
    description: z.string(),
    owner_id: z.string().nullable().optional(),
    owner_name: z.string().nullable(),
  })
  .transform((raw) => ({
    id: raw.id,
    name: raw.name,
    displayName: raw.display_name ?? null,
    iconUrl: raw.icon_url ?? null,
    description: raw.description,
    ownerId: raw.owner_id ?? null,
    ownerName: raw.owner_name,
  }));
export type DirectoryAgent = z.infer<typeof directoryAgentSchema>;
