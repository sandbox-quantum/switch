/**
 * Core Switch server types shared between Console and the gateway: server
 * connections, remote agents/rooms, auth config, and agent provisioning.
 *
 * This is a minimal subset extracted from Console's switch-servers module,
 * containing only what the shared agent management UI needs.
 */

import type { CloudVersion } from '../model/cloud-update';

export type SwitchServer = {
  id: string;
  name: string;
  url: string;
  dashboardUrl: string | null;
  managed: boolean;
  managementKind: 'local' | 'remote' | null;
  sshHost: string | null;
  createdAt: string;
  updatedAt: string;
};

export type RemoteAgentSummary = {
  id: string;
  name: string;
  description: string;
  connectorType: string;
  ownerId: string | null;
  ownerName: string | null;
  knownAgentType: string | null;
  knownAgentOptions: Record<string, unknown> | null;
  addressingPolicy: AddressingPolicy | null;
  midTurnDelivery?: 'steer' | 'queue';
  iconUrl: string | null;
  displayName: string | null;
  createdAt: string;
};

export type AddressingDimension = '*' | string[];

export type AddressingRule = {
  rooms: AddressingDimension;
  room_groups: AddressingDimension;
  users: AddressingDimension;
  agents: AddressingDimension;
  owner?: boolean;
  owner_agents?: boolean;
  platform?: boolean;
};

export type AddressingPolicy = {
  rules: AddressingRule[];
};

export type SwitchUser = {
  id: string;
  name: string;
  email: string;
  role: string;
  hasPassword?: boolean;
  server: SwitchServerDeclaration | null;
};

export type SwitchServerDeclaration = {
  version: string | null;
  contracts: Record<string, { speaks: number; accepts: number }>;
};

export type CloudMachine = {
  machine_id: string;
  state:
    | 'queued'
    | 'provisioning'
    | 'ready'
    | 'stopping'
    | 'stopped'
    | 'error'
    | 'retained'
    | 'deleting'
    | 'deleted';
  desired_state: 'running' | 'stopped' | 'retained' | 'deleted';
  stop_reason: 'idle' | 'owner' | null;
  stopped_by_admin: boolean;
  sleeping: boolean;
  revision: number;
  instance_type: string | null;
  error: string | null;
  error_code: string | null;
  retain_until: string | null;
  heartbeat_at: string | null;
  disk: { total_bytes: number; available_bytes: number } | null;
  memory: { total_bytes: number; available_bytes: number } | null;
  agents: string[];
  controller_id: string | null;
  /** `box` for a Switch Cloud box; absent from servers without a box cluster. */
  backend?: 'vm' | 'box';
  /**
   * A box still starting: `kind` is `first` until it has ever been ready, then
   * `wake`; `since` when the request that needed it came in; `from_pool` true
   * when a waiting box was handed out, false when one is being built (absent
   * from servers that don't say). Null otherwise; absent without a box cluster.
   */
  start?: {
    kind: 'first' | 'wake';
    since: string | null;
    waiting_for_room: boolean;
    from_pool?: boolean;
  } | null;
  /**
   * Its version and any update the owner asked for; absent from servers from
   * before a cloud device could be updated on request.
   */
  version?: CloudVersion;
};

export type RemoteBridge = {
  id: string;
  type: string;
  displayName: string;
  status: string;
  isDefault: boolean;
  preconfigured: boolean | null;
  homeUrl: string | null;
  channelCreationSupported: boolean;
  canCreateChannels: boolean;
  /** Why a new channel cannot be made here even so (a Teams connection in no team yet), or null. */
  channelCreationBlocker: string | null;
  directorySearchSupported: boolean;
  directorySearchHint: string;
  attention: string | null;
  teamPlacementSupported: boolean;
  channelIdsRefused: string | null;
  privateChannels: boolean | null;
  privateChannelNeedsLinkedAccount: boolean;
  publicChannelAddsCreator: boolean;
  receivesWebhooks: boolean;
  webhookUrl: string | null;
  commands: Record<string, string>;
};

export type RoomAccess = 'public' | 'private';

export type NewRoomChannel =
  | { kind: 'new'; private: boolean }
  | { kind: 'existing'; externalChannelId: string };

export type RemoteRoomSummary = {
  id: string;
  name: string;
  description: string;
  instructions: string | null;
  bridgeId: string | null;
  bridgeType: string | null;
  externalChannelId: string | null;
  channelType: string | null;
  createdAt: string;
};

export type CreateRoomResult =
  | { kind: 'created'; room: RemoteRoomSummary }
  | { kind: 'unauthenticated' }
  | { kind: 'bridge-unavailable'; message?: string }
  | { kind: 'invalid-request'; message?: string }
  | { kind: 'error'; message?: string };

/**
 * One credential field a messaging app needs, read from the JSON Schema the
 * server derives from the platform's config model, so a field a server adds
 * appears without an app release.
 */
export type BridgeConfigField = {
  key: string;
  label: string;
  description: string | null;
  required: boolean;
  /** Typed masked and kept out of logs. */
  secret: boolean;
  /** A boolean posts a real boolean: the server rejects an empty string as one. */
  kind: 'string' | 'boolean';
  /** What an untouched field posts. */
  default: string | boolean | null;
};

/** A messaging app a server can connect, with what connecting one asks for. */
export type MessagingAppType = {
  key: string;
  fields: BridgeConfigField[];
  channelCreationSupported: boolean;
  /** Whether its people can be searched, which linking an account needs. */
  directorySearchSupported: boolean;
  /** Whether its connections receive the platform's events on an address of their own,
   * which the platform has to be able to reach. */
  receivesWebhooks: boolean;
  /** For a type that receives webhooks, whether the server has a public address for
   * the platform to send them to; null where the server doesn't say. */
  publicAddress: boolean | null;
};

/** A platform whose chats are connected one at a time with a link or code (the Switch Telegram app). */
export type ClaimablePlatform = {
  platform: string;
  /** The workspace already has this platform's connection. */
  connected: boolean;
  canAddChat: boolean;
};

/** What the server's own messaging apps offer the signed-in person. */
export type MessagingAppOffers = {
  /** Platforms added with a consent screen. Empty for anyone but an admin. */
  installable: string[];
  claimable: ClaimablePlatform[];
};

/** A one-time link and code that connect a chat, and the bot's handle to search for. */
export type ChatClaim = {
  url: string;
  code: string;
  botHandle: string;
};

/** A Slack app of your own: Slack's create-app page, filled in for this server. */
export type SlackOwnAppSetup = {
  createUrl: string;
  /** The manifest as JSON, for pasting by hand; null from a server that does not send it. */
  manifestJson: string | null;
};

/** Both tokens of a Slack app work, and the workspace they belong to. */
export type SlackTokensChecked = { workspaceId: string; workspaceName: string; botName: string };

/** A Zulip organization, as its server describes itself. */
export type ZulipServerInfo = {
  /** The organization's own address, which the connection uses. */
  realmUrl: string;
  realmName: string;
  zulipVersion: string;
  featureLevel: number;
  /** Whether it runs a Zulip Switch works with: 11.0 or later. */
  supported: boolean;
};

/** A person's Zulip account, as its zuliprc gives it. */
export type ZulipAccount = { email: string; apiKey: string };

/** A person's Zulip account, to check before Switch makes its bot with it. */
export type ZulipAccountToCheck = ZulipAccount & { serverUrl: string };

/** A Zulip bot of your own, to check before connecting it. */
export type ZulipBot = {
  serverUrl: string;
  botEmail: string;
  apiKey: string;
  /** The account that makes one bot per agent, checked too; null to check the bot alone. */
  owner: ZulipAccount | null;
};

/**
 * How Switch shows an agent at work on Zulip: by editing its own message as
 * it goes, or, where the organization limits editing, with a 👀 reaction and
 * the answer as a new message.
 */
export type ZulipTurnMode = 'live' | 'reactions';

/** A person's account Switch can make its bot with: its organization, the name Zulip gives
 * the person, and the turn mode the organization gets. */
export type ZulipAccountChecked = ZulipServerInfo & {
  fullName: string;
  turnMode: ZulipTurnMode;
};

/** A Zulip bot that works: its organization, its name, who owns it and the turn mode it gets. */
export type ZulipBotChecked = ZulipServerInfo & {
  botFullName: string;
  botEmail: string;
  /** As Zulip names them; null where Zulip names no owner. */
  ownerName: string | null;
  /** The account that makes the agents' bots, as Zulip names it; null where none was given. */
  agentBotsOwnerName: string | null;
  turnMode: ZulipTurnMode;
};
