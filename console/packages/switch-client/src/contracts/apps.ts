import { z } from 'zod';
import { chatSummarySchema } from './chats';

/**
 * An app installed in the workspace: what Switch knows of a client app built
 * on it (its addresses, the kinds of room it owns, the plug-ins it uses, its
 * settings) and its actions, each a template run with the caller's inputs.
 */
export const appActionParamSchema = z.object({
  name: z.string(),
  type: z.string(),
  /** Takes a list of values rather than one. */
  multiple: z.boolean(),
  required: z.boolean(),
  default: z.unknown().optional(),
  description: z.string().nullable().optional(),
});
export type AppActionParam = z.infer<typeof appActionParamSchema>;

export const appActionSchema = z.object({
  name: z.string(),
  title: z.string(),
  agentsMayRun: z.boolean(),
  params: z.array(appActionParamSchema),
});
export type AppAction = z.infer<typeof appActionSchema>;

export const appSchema = z.object({
  slug: z.string(),
  name: z.string(),
  urls: z.array(z.string()),
  roomKinds: z.array(z.string()),
  plugins: z.array(z.string()),
  settings: z.record(z.string(), z.unknown()),
  declared: z.boolean(),
  actions: z.array(appActionSchema),
});
export type App = z.infer<typeof appSchema>;

/** What running an action answers: the rooms it made, as the chat list shows them. */
export const appActionRunSchema = z.object({ rooms: z.array(chatSummarySchema) });
export type AppActionRun = z.infer<typeof appActionRunSchema>;

/** An app as it is installed and changed: the JSON its manifest is, which installing and replacing take. */
export type AppManifest = {
  slug: string;
  name: string;
  urls: string[];
  roomKinds: string[];
  plugins: string[];
  settings: Record<string, unknown>;
  actions: unknown[];
};
