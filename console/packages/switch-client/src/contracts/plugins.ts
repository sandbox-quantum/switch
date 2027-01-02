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
 * under `selfCheckedPaths`. A store Switch keeps itself (`kept`) has no
 * address of its own, and its `baseUrl` is null.
 */
export const pluginStoreSchema = z.object({
  baseUrl: z.string().nullable(),
  /** Switch keeps the items itself. False from a server that predates kept stores. */
  kept: z.boolean().default(false),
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

/** Who uploaded a version: a person, or an agent publishing from its machine. */
export const pluginPublisherSchema = z.object({
  kind: z.enum(['user', 'agent']),
  id: z.string(),
  name: z.string(),
});
export type PluginPublisher = z.infer<typeof pluginPublisherSchema>;

/**
 * How a plug-in is shown where apps are listed: the steps of how it works,
 * the colour of its tile, and its cover image.
 */
export const pluginAboutSchema = z.object({
  howItWorks: z.array(z.string()),
  color: z.string().nullable(),
  /** Names the cover image as it is now, changing when the image does; null where it has none. */
  cover: z.string().nullable().default(null),
});
export type PluginAbout = z.infer<typeof pluginAboutSchema>;

const NO_ABOUT: PluginAbout = { howItWorks: [], color: null, cover: null };

/** One thing a plug-in asks the workspace to fill in, and what it is filled with. */
export const pluginSetupSchema = z.object({
  key: z.string(),
  type: z.enum(['agent', 'choice', 'text']),
  label: z.string(),
  description: z.string(),
  required: z.boolean(),
  /** What a choice is picked from. */
  options: z.array(z.string()),
  placeholder: z.string().nullable(),
  /** Empty where it is not filled in. */
  value: z.string(),
});
export type PluginSetup = z.infer<typeof pluginSetupSchema>;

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
  /** Always false; older releases of this client required it. */
  declared: z.boolean().optional(),
  /**
   * Switch serves its screens from an uploaded package: `urls` is then their
   * one address. False from a server that predates hosted plug-ins.
   */
  hosted: z.boolean().default(false),
  /** The version of the package being served; null until one is made live. */
  liveVersion: z.number().int().nullable().default(null),
  /**
   * Where any version of a hosted plug-in is served, with `{version}` for
   * its number; null where the server has no address for plug-ins.
   */
  previewUrlTemplate: z.string().nullable().default(null),
  /** Empty from a server that predates it. */
  about: pluginAboutSchema.default(NO_ABOUT),
  /** What it asks the workspace to fill in. Empty from a server that predates it. */
  setup: z.array(pluginSetupSchema).default([]),
  /** How many required entries of `setup` are empty: while any is, its actions are refused. */
  needsSetup: z.number().int().default(0),
  /** Who uploaded its first version; null for one installed from a manifest. */
  madeBy: pluginPublisherSchema.nullable().default(null),
  /**
   * The signed-in person may rename it, remove it and work on its versions:
   * a workspace admin, or whoever made it. False from a server that predates
   * it, where only admins manage plug-ins and the server refuses the rest.
   */
  canManage: z.boolean().default(false),
  createdAt: z.string(),
});
export type Plugin = z.infer<typeof pluginSchema>;

/**
 * One uploaded package of a plug-in Switch hosts. A version is kept as
 * uploaded and never changes; nothing people see changes until one is made
 * live.
 */
export const pluginVersionSchema = z.object({
  slug: z.string(),
  version: z.number().int(),
  note: z.string(),
  /** The files of its screens, and their bytes together. */
  files: z.number().int(),
  bytes: z.number().int(),
  publishedBy: pluginPublisherSchema,
  createdAt: z.string(),
  live: z.boolean(),
  /** Where this version is served, live or not; null where the server has no address for plug-ins. */
  previewUrl: z.string().nullable(),
});
export type PluginVersion = z.infer<typeof pluginVersionSchema>;

/** A plug-in's versions, newest first, and which one is live: null where none is, or it is not installed yet. */
export const pluginVersionListSchema = z.object({
  versions: z.array(pluginVersionSchema),
  liveVersion: z.number().int().nullable(),
});
export type PluginVersionList = z.infer<typeof pluginVersionListSchema>;

/** A slug with versions uploaded and no plug-in installed yet, named as its newest version's manifest names it. */
export const pluginDraftSchema = z.object({
  slug: z.string(),
  name: z.string(),
  description: z.string().nullable().default(null),
  about: pluginAboutSchema.default(NO_ABOUT),
  setup: z.array(pluginSetupSchema).default([]),
  needsSetup: z.number().int().default(0),
  madeBy: pluginPublisherSchema.nullable().default(null),
  versions: z.number().int(),
  latest: pluginVersionSchema,
});
export type PluginDraft = z.infer<typeof pluginDraftSchema>;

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
    /** Left out with `store: 'switch'`, where Switch keeps the items itself. */
    baseUrl?: string;
    store?: 'switch';
    types: unknown[];
    relayUrl?: string;
    openPaths?: string[];
    selfCheckedPaths?: string[];
  };
  /** Either the `urls` the screens are served at, or `hosted: true` for Switch to serve them from a package. */
  screens?: { urls?: string[]; hosted?: boolean };
  rooms?: { kinds: string[]; actions: unknown[] };
  agents?: { key: string; description: string; instructions: string }[];
  settings?: Record<string, unknown>;
  /** What the workspace fills in, each entry naming the setting it fills by `key`. */
  setup?: {
    key: string;
    type: 'agent' | 'choice' | 'text';
    label: string;
    description: string;
    required?: boolean;
    options?: string[];
    placeholder?: string;
  }[];
  /** `cover` is the path of an image under the package's `ui/` folder. */
  about?: { howItWorks?: string[]; color?: string; cover?: string };
};
