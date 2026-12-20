import { z } from 'zod';
import { chatSummarySchema } from './chats';

/**
 * A plug-in installed in the workspace: everything installed together from
 * one manifest. Every part after its name is optional: a store keeping items
 * in rooms, where the screens of its web app are served, the kinds of room it
 * owns and the actions that make them (each a template run with the caller's
 * inputs), the agents it needs, and its settings.
 */
export const pluginActionParamSchema = z.object({
  name: z.string(),
  type: z.string(),
  /** Takes a list of values rather than one. */
  multiple: z.boolean(),
  required: z.boolean(),
  default: z.unknown().optional(),
  description: z.string().nullable().optional(),
});
export type PluginActionParam = z.infer<typeof pluginActionParamSchema>;

export const pluginActionSchema = z.object({
  name: z.string(),
  title: z.string(),
  agentsMayRun: z.boolean(),
  params: z.array(pluginActionParamSchema),
});
export type PluginAction = z.infer<typeof pluginActionSchema>;

export const pluginItemTypeSchema = z.object({
  name: z.string(),
  instructions: z.string(),
  accesses: z.array(z.string()),
});
export type PluginItemType = z.infer<typeof pluginItemTypeSchema>;

/**
 * The plug-in's store: where it is and the types of item it keeps. Agents
 * reach it through Switch's relay, which forwards to `relayUrl` (or
 * `baseUrl`) and lets through with no pass the GETs of `openPaths` and those
 * under `selfCheckedPaths`.
 */
export const pluginStoreSchema = z.object({
  baseUrl: z.string(),
  itemTypes: z.array(pluginItemTypeSchema),
  relayUrl: z.string().nullable(),
  openPaths: z.array(z.string()),
  selfCheckedPaths: z.array(z.string()),
});
export type PluginStore = z.infer<typeof pluginStoreSchema>;

/** An agent the plug-in needs, with the instructions it brings. */
export const pluginAgentSchema = z.object({
  key: z.string(),
  description: z.string(),
  instructions: z.string(),
});
export type PluginAgent = z.infer<typeof pluginAgentSchema>;

export const pluginSchema = z.object({
  pluginId: z.string(),
  slug: z.string(),
  name: z.string(),
  description: z.string().nullable(),
  /** Null for a plug-in that keeps no items. */
  store: pluginStoreSchema.nullable(),
  /** Where its screens are served. */
  urls: z.array(z.string()),
  roomKinds: z.array(z.string()),
  actions: z.array(pluginActionSchema),
  agents: z.array(pluginAgentSchema),
  settings: z.record(z.string(), z.unknown()),
  /** Installed by the server's configuration rather than by an admin. */
  declared: z.boolean(),
  createdAt: z.string(),
});
export type Plugin = z.infer<typeof pluginSchema>;

/**
 * What installing or changing a plug-in answers: the plug-in, and the secret
 * its store shares with Switch where this write made one. Shown this once;
 * Switch never shows it again.
 */
export const installedPluginSchema = z.object({
  plugin: pluginSchema,
  secret: z.string().nullable(),
});
export type InstalledPlugin = z.infer<typeof installedPluginSchema>;

/** What running an action answers: the rooms it made, as the chat list shows them. */
export const pluginActionRunSchema = z.object({ rooms: z.array(chatSummarySchema) });
export type PluginActionRun = z.infer<typeof pluginActionRunSchema>;

/** A plug-in as it is installed and changed: the JSON its manifest is, which installing and replacing take. */
export type PluginManifest = {
  slug: string;
  name: string;
  description?: string;
  items?: {
    baseUrl: string;
    types: unknown[];
    relayUrl?: string;
    openPaths?: string[];
    selfCheckedPaths?: string[];
  };
  screens?: { urls: string[] };
  rooms?: { kinds: string[]; actions: unknown[] };
  agents?: { key: string; description: string; instructions: string }[];
  settings?: Record<string, unknown>;
};
