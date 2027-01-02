import { z } from 'zod';
import { chatSummarySchema } from './chats';

/**
 * A app installed in the workspace: everything installed together from
 * one manifest. Every part after its name is optional: a store keeping items
 * in rooms, where the screens of its web app are served, the kinds of room it
 * owns and the actions that make them (each a template run with the caller's
 * inputs), the agents it needs, and its settings.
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

export const appItemTypeSchema = z.object({
  name: z.string(),
  instructions: z.string(),
  accesses: z.array(z.string()),
});
export type AppItemType = z.infer<typeof appItemTypeSchema>;

/**
 * The app's store: where it is and the types of item it keeps. Agents
 * reach it through Switch's relay, which forwards to `relayUrl` (or
 * `baseUrl`) and lets through with no pass the GETs of `openPaths` and those
 * under `selfCheckedPaths`. A store Switch keeps itself (`kept`) has no
 * address of its own, and its `baseUrl` is null.
 */
export const appStoreSchema = z.object({
  baseUrl: z.string().nullable(),
  /** Switch keeps the items itself. False from a server that predates kept stores. */
  kept: z.boolean().default(false),
  itemTypes: z.array(appItemTypeSchema),
  relayUrl: z.string().nullable(),
  openPaths: z.array(z.string()),
  selfCheckedPaths: z.array(z.string()),
});
export type AppStore = z.infer<typeof appStoreSchema>;

/** An agent the app needs, with the instructions it brings. */
export const appAgentSchema = z.object({
  key: z.string(),
  description: z.string(),
  instructions: z.string(),
});
export type AppAgent = z.infer<typeof appAgentSchema>;

/** Who uploaded a version: a person, or an agent publishing from its machine. */
export const appPublisherSchema = z.object({
  kind: z.enum(['user', 'agent']),
  id: z.string(),
  name: z.string(),
});
export type AppPublisher = z.infer<typeof appPublisherSchema>;

/**
 * How a app is shown where apps are listed: the steps of how it works,
 * the colour of its tile, and its cover image.
 */
export const appAboutSchema = z.object({
  howItWorks: z.array(z.string()),
  color: z.string().nullable(),
  /** Names the cover image as it is now, changing when the image does; null where it has none. */
  cover: z.string().nullable().default(null),
});
export type AppAbout = z.infer<typeof appAboutSchema>;

const NO_ABOUT: AppAbout = { howItWorks: [], color: null, cover: null };

/** One thing a app asks the workspace to fill in, and what it is filled with. */
export const appSetupSchema = z.object({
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
  /** Links an agent slot to a manifest `agents[]` entry for guided creation. */
  agentKey: z.string().nullable().optional().default(null),
  /** Whether actions auto-invite the designated agent into rooms. */
  autoInvite: z.boolean().optional().default(false),
  /** Live presence of the bound agent ('online' | 'offline' | 'sleeping' | 'missing' | null). */
  agentStatus: z
    .enum(['online', 'offline', 'sleeping', 'missing'])
    .nullable()
    .optional()
    .default(null),
});
export type AppSetup = z.infer<typeof appSetupSchema>;

export const appSchema = z.object({
  appId: z.string(),
  slug: z.string(),
  name: z.string(),
  description: z.string().nullable(),
  /** Null for a app that keeps no items. */
  store: appStoreSchema.nullable(),
  /** Where its screens are served. */
  urls: z.array(z.string()),
  roomKinds: z.array(z.string()),
  actions: z.array(appActionSchema),
  agents: z.array(appAgentSchema),
  settings: z.record(z.string(), z.unknown()),
  /** Always false; older releases of this client required it. */
  declared: z.boolean().optional(),
  /**
   * Switch serves its screens from an uploaded package: `urls` is then their
   * one address. False from a server that predates hosted apps.
   */
  hosted: z.boolean().default(false),
  /** The version of the package being served; null until one is made live. */
  liveVersion: z.number().int().nullable().default(null),
  /**
   * Where any version of a hosted app is served, with `{version}` for
   * its number; null where the server has no address for apps.
   */
  previewUrlTemplate: z.string().nullable().default(null),
  /** Empty from a server that predates it. */
  about: appAboutSchema.default(NO_ABOUT),
  /** What it asks the workspace to fill in. Empty from a server that predates it. */
  setup: z.array(appSetupSchema).default([]),
  /** How many required entries of `setup` are empty: while any is, its actions are refused. */
  needsSetup: z.number().int().default(0),
  /** Who uploaded its first version; null for one installed from a manifest. */
  madeBy: appPublisherSchema.nullable().default(null),
  /**
   * The signed-in person may rename it, remove it and work on its versions:
   * a workspace admin, or whoever made it. False from a server that predates
   * it, where only admins manage apps and the server refuses the rest.
   */
  canManage: z.boolean().default(false),
  /** True when this app is provisioned from the official Switch catalog. */
  official: z.boolean().optional().default(false),
  officialSlug: z.string().nullable().optional().default(null),
  officialPinnedVersion: z.number().int().nullable().optional().default(null),
  /** Who in the workspace may see and open this app. */
  visibility: z.enum(['workspace', 'admins']).optional().default('workspace'),
  /** Emergency server-operator disable flag. */
  disabledByOperator: z.boolean().optional().default(false),
  createdAt: z.string(),
});
export type App = z.infer<typeof appSchema>;

export const hiddenOfficialAppSchema = z.object({
  slug: z.string(),
  name: z.string(),
  description: z.string().nullable(),
  hiddenAt: z.string(),
});
export type HiddenOfficialApp = z.infer<typeof hiddenOfficialAppSchema>;

export const createSetupAgentResponseSchema = z.object({
  agentId: z.string(),
  agentName: z.string(),
  managed: z.boolean(),
  apiKey: z.string().nullable().optional().default(null),
});
export type CreateSetupAgentResponse = z.infer<typeof createSetupAgentResponseSchema>;

export const appsRolloutWorkspaceSchema = z.object({
  id: z.string(),
  slug: z.string(),
  name: z.string(),
  organizationId: z.string().nullable(),
  appsEnabled: z.boolean().nullable(),
  effectiveEnabled: z.boolean(),
  effectiveSource: z.enum(['flag', 'workspace', 'organization', 'server_default']),
  installedApps: z.number().int(),
});
export type AppsRolloutWorkspace = z.infer<typeof appsRolloutWorkspaceSchema>;

export const appsRolloutOrgSchema = z.object({
  id: z.string(),
  slug: z.string(),
  name: z.string(),
  appsEnabled: z.boolean().nullable(),
  workspaces: z.array(appsRolloutWorkspaceSchema),
});
export type AppsRolloutOrg = z.infer<typeof appsRolloutOrgSchema>;

export const appsRolloutOverviewSchema = z.object({
  flagEnabled: z.boolean(),
  rolloutMode: z.enum(['allowlist', 'enabled_by_default']),
  organizations: z.array(appsRolloutOrgSchema),
  unassignedWorkspaces: z.array(appsRolloutWorkspaceSchema),
});
export type AppsRolloutOverview = z.infer<typeof appsRolloutOverviewSchema>;

/**
 * One uploaded package of a app Switch hosts. A version is kept as
 * uploaded and never changes; nothing people see changes until one is made
 * live.
 */
export const appVersionSchema = z.object({
  slug: z.string(),
  version: z.number().int(),
  note: z.string(),
  /** The files of its screens, and their bytes together. */
  files: z.number().int(),
  bytes: z.number().int(),
  publishedBy: appPublisherSchema,
  createdAt: z.string(),
  live: z.boolean(),
  /** Where this version is served, live or not; null where the server has no address for apps. */
  previewUrl: z.string().nullable(),
});
export type AppVersion = z.infer<typeof appVersionSchema>;

/** A app's versions, newest first, and which one is live: null where none is, or it is not installed yet. */
export const appVersionListSchema = z.object({
  versions: z.array(appVersionSchema),
  liveVersion: z.number().int().nullable(),
});
export type AppVersionList = z.infer<typeof appVersionListSchema>;

/** A slug with versions uploaded and no app installed yet, named as its newest version's manifest names it. */
export const appDraftSchema = z.object({
  slug: z.string(),
  name: z.string(),
  description: z.string().nullable().default(null),
  about: appAboutSchema.default(NO_ABOUT),
  setup: z.array(appSetupSchema).default([]),
  needsSetup: z.number().int().default(0),
  madeBy: appPublisherSchema.nullable().default(null),
  versions: z.number().int(),
  latest: appVersionSchema,
});
export type AppDraft = z.infer<typeof appDraftSchema>;

/**
 * What installing or changing a app answers: the app, and the secret
 * its store shares with Switch where this write made one. Shown this once;
 * Switch never shows it again.
 */
export const installedAppSchema = z.object({
  app: appSchema,
  secret: z.string().nullable(),
});
export type InstalledApp = z.infer<typeof installedAppSchema>;

/** What running an action answers: the rooms it made, as the chat list shows them. */
export const appActionRunSchema = z.object({ rooms: z.array(chatSummarySchema) });
export type AppActionRun = z.infer<typeof appActionRunSchema>;

/** A app as it is installed and changed: the JSON its manifest is, which installing and replacing take. */
export type AppManifest = {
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
