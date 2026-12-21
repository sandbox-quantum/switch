/**
 * Shared types for the Switch-server integration: the gateways Switch Console can
 * connect to, the auth methods they offer, and the read-only summaries of the
 * remote agents/rooms Switch Console queries live from the active server.
 *
 * The gateway is OIDC-*mediated* (it is the OIDC client; Switch Console just rides
 * the flow and captures the resulting session cookie), and authenticates every
 * management call with the `switch_auth` cookie. Switch Console stores that cookie
 * in the encrypted secrets store, never in plain settings.
 */

import type {
  DecisionSaveResult,
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
  DefaultRouting,
} from '@switch-console/chat-ui/contracts/decision-routing';
import type {
  DefaultRoutingMode,
  RoomRouting,
  RoomRoutingChange,
} from '@switch-console/switch-client/contracts/room-settings';
import type {
  RoomAgentSettings,
  RoomSettingField,
} from '@switch-console/switch-client/contracts/room-settings';
import { WORKSPACE_PARAM } from './dashboard-pages';

/**
 * Origin (protocol + host + port, lowercased) of a URL, or null if unparseable.
 * Agents are matched to servers by origin rather than full URL: an agent's
 * `SWITCH_API_ENDPOINT` and a server's API URL share a host but may differ in
 * path, so comparing origins is the robust match.
 */
export function urlOrigin(url: string): string | null {
  try {
    return new URL(url.trim()).origin.toLowerCase();
  } catch {
    return null;
  }
}

/**
 * A server's address as a person reads it: its host and port, without the
 * scheme or a path. The URL as given when it does not parse.
 */
export function urlHost(url: string): string {
  try {
    return new URL(url.trim()).host || url;
  } catch {
    return url;
  }
}

/**
 * Whether two Switch API endpoints name the same server. This is how an agent's
 * on-disk `SWITCH_API_ENDPOINT` is matched to a registered server, so the main
 * process and the renderer must agree on it: the renderer decides which discovered
 * agents are offered as importable, and the main process enforces it.
 *
 * Origins are compared when both parse — path and trailing slash are not
 * differences. Unparseable input falls back to a trimmed string comparison rather
 * than reporting a match it cannot vouch for.
 */
export function sameApiEndpoint(a: string, b: string): boolean {
  const originA = urlOrigin(a);
  const originB = urlOrigin(b);
  if (originA && originB) return originA === originB;
  return a.trim().replace(/\/+$/, '') === b.trim().replace(/\/+$/, '');
}

/**
 * One spelling per server address, so two that name the same server compare
 * equal: scheme and host lowercased, a default port dropped, no trailing slash,
 * a path kept. Input that does not parse is only trimmed.
 */
export function normaliseServerUrl(url: string): string {
  const trimmed = url.trim();
  try {
    const parsed = new URL(trimmed);
    return `${parsed.protocol}//${parsed.host}${parsed.pathname}`.replace(/\/+$/, '');
  } catch {
    return trimmed.replace(/\/+$/, '');
  }
}

/** Where a server's dashboard pages open: its own address, unless it still
 * keeps the dashboard elsewhere. */
export function dashboardOrigin(server: Pick<SwitchServer, 'url' | 'dashboardUrl'>): string {
  return server.dashboardUrl ?? server.url;
}

/**
 * The address of one of a server's dashboard pages, in the workspace
 * `tenantId` names when it names one. The dashboard switches to it on arrival
 * (`?workspace=`), so the page is that workspace's rather than whichever one
 * the browser, or the session Console last used, had selected. A dashboard
 * from before ignores it.
 */
export function dashboardPageUrl(
  server: Pick<SwitchServer, 'url' | 'dashboardUrl'>,
  path: string,
  tenantId: string | null
): string {
  const page = `${dashboardOrigin(server).replace(/\/+$/, '')}/${path}`;
  return tenantId === null ? page : `${page}?${WORKSPACE_PARAM}=${encodeURIComponent(tenantId)}`;
}

/** A registered Switch server. Non-secret connection metadata only. */
export type SwitchServer = {
  id: string;
  name: string;
  /** The server's one address, e.g. `https://switch.example.com`: the origin
   * of switch-core, which serves the agent API at its root, the management API
   * under `${url}/gateway`, and the dashboard. What an agent's
   * `SWITCH_API_ENDPOINT` points at, and what an onboarded agent is matched to
   * its server by. */
  url: string;
  /** Where the dashboard opens when `url` does not serve it, else null. Open
   * dashboard pages through {@link dashboardOrigin}, never from this directly.
   *
   * A fallback with an end date. A server older than switch-core serving its
   * own dashboard keeps the gateway address it was registered with (migration
   * 0052), cleared once its `url` answers with the dashboard; a managed stack
   * gets its dashboard container's port while the compose it runs still has
   * one. Remove it once Console no longer supports servers that predate the
   * built-in dashboard and the bundled compose no longer runs the container. */
  dashboardUrl: string | null;
  /** True when Switch Console runs this server itself (docker compose). Managed
   * servers are driven by the lifecycle controls, not the add/edit-server UI. */
  managed: boolean;
  /** Where a managed server runs: `local` (this computer's Docker) or `remote`
   * (a host's Docker over SSH). Null for external (non-managed) servers. Legacy
   * managed rows with no kind are read as `local`. */
  managementKind: 'local' | 'remote' | null;
  /** SSH alias of the host a remote-managed server runs on. Null for local and
   * external servers. */
  sshHost: string | null;
  createdAt: string;
  updatedAt: string;
};

/**
 * Whether Switch Console runs this server on this computer. Its stack listens
 * on loopback only, so nobody on another computer can reach it, and an
 * invitation would hand them a link to this machine's `localhost`. A server
 * Console runs on an SSH host is not one: other Consoles with access to that
 * host open the same stack.
 */
export function runsOnThisComputer(
  server: Pick<SwitchServer, 'managed' | 'managementKind'>
): boolean {
  return server.managed && server.managementKind !== 'remote';
}

export type AddServerParams = {
  name: string;
  url: string;
};

/** What a managed stack registers itself with: its own address, and where its
 * dashboard container answers while it still runs one. */
export type ManagedServerParams = {
  name: string;
  url: string;
  dashboardUrl: string | null;
};

/** Identifies which managed server to upsert/look up: the single local stack,
 * or the remote stack on a given SSH host. */
export type ManagedServerRef = { kind: 'local' } | { kind: 'remote'; sshHost: string };

export type UpdateServerParams = {
  id: string;
  name: string;
  url: string;
};

/** Rename a server (display name only). Works for managed and external servers;
 * URLs and managed metadata are untouched. */
export type RenameServerParams = {
  id: string;
  name: string;
};

/**
 * What happened to one agent when a server's address was cascaded to its
 * members. `updated` — the agent's `SWITCH_API_ENDPOINT` was rewritten.
 * `not-provisioned` — the agent has no Switch credentials on disk yet, so there
 * was nothing to update (skipped, not an error). `failed` — the rewrite threw
 * (e.g. an unreachable SSH host); `error` carries why.
 */
export type AgentApiUrlPropagationOutcome = 'updated' | 'not-provisioned' | 'failed';

/** Per-agent result of a server-address cascade. */
export type AgentApiUrlPropagation = {
  agentId: string;
  agentName: string;
  /** Where the agent's config lives: a local dir vs. an SSH host. */
  location: 'local' | 'remote';
  outcome: AgentApiUrlPropagationOutcome;
  /** Present only when `outcome === 'failed'`. */
  error?: string;
};

/** Summary of cascading a server's address edit to its member agents. */
export type ServerApiUrlPropagation = {
  /** True when the address actually changed, so propagation ran. When false the
   * `agents` list is empty (the edit was name-only). */
  urlChanged: boolean;
  agents: AgentApiUrlPropagation[];
};

/** Result of editing a server: the saved record plus the agent-config cascade. */
export type UpdateServerResult = {
  server: SwitchServer;
  propagation: ServerApiUrlPropagation;
};

/**
 * Where on the app's page the sign-in page of a server signing in through
 * WorkOS AuthKit goes, in the page's own pixels from its top left corner.
 */
export type SignInViewBounds = { x: number; y: number; width: number; height: number };

/** Authentication and account capabilities — read unauthenticated from
 * `GET /gateway/auth/config` so the UI shows the right options. */
export type SwitchAuthConfig = {
  passwordLoginEnabled: boolean;
  oidcEnabled: boolean;
  /** Button label for the OIDC provider (e.g. "Okta"), or null. */
  oidcProviderLabel: string | null;
  /** One sign-in button each (Google, GitHub…); empty for one button labelled as above. */
  oidcLoginOptions: { id: string; label: string }[];
  /** Whether the server can hand a sign-in back to this computer, so the
   * system browser can be used; false for a server predating it. */
  oidcBrowserHandoff: boolean;
  /**
   * Who the server's browser sign-in goes through (`sign_in_provider`):
   * `workos` for WorkOS AuthKit's hosted page, which Console can show on its
   * own sign-in page; `oidc` for a generic OIDC provider. Null with no browser
   * sign-in, and for a server predating the field, which keeps the browser.
   */
  signInProvider: 'workos' | 'oidc' | null;
  /** Whether anyone may create an account with an email and password. False
   * for a server predating the field. */
  signupEnabled: boolean;
  /** Whether this server allows self-service account deletion. False on older servers. */
  accountDeletionEnabled: boolean;
  /** Whether this server allows test-account resets. False on older servers. */
  testAccountResetEnabled: boolean;
  /**
   * Which kind of server it says it is (`deployment_kind`): Switch Cloud, one a
   * Switch Console runs, or one someone runs themselves. Null for a server
   * predating the field, or a value this app does not know.
   */
  deploymentKind: 'switch_cloud' | 'managed_by_console' | 'self_hosted' | null;
};

/**
 * Where resetting a test account has got to: `finished` once it is wiped and
 * this Console signed out of it; otherwise `waiting` says what it waits on (a
 * cloud machine still being torn down), and asking again carries on.
 */
export type TestAccountResetProgress = { finished: boolean; waiting: string | null };

/**
 * What this computer stopped once an account was deleted on a server: the
 * server deleted the account's agents and revoked its machines, so anything
 * here still running for them would only retry with dead credentials. Nothing
 * local is deleted.
 */
export type StoppedForDeletedAccount = {
  /** The account's agents on this computer, stopped and kept, with their folders. */
  stopped: string[];
  /** Agents that could not be stopped now, and why. They stay stopped from the next launch. */
  failed: { name: string; error: string }[];
  /**
   * Agents left running because Switch could not be asked whether they were the
   * account's: the deletion went ahead, and they are the person's to check.
   */
  unconfirmed: string[];
  /** Whether this computer's managed-agents machine for the server was stopped. */
  machine: boolean;
  /**
   * Why that machine was left running, when this computer is one and was: it
   * is another account's, or Switch could not be asked whose it is.
   */
  machineLeftRunning: 'another_account' | 'unconfirmed' | null;
};

/**
 * Where deleting an account has got to: `finished` once it is gone, this
 * Console signed out of it, and what this computer ran for it stopped (said in
 * `stopped`); otherwise `waiting` says what it waits on (a cloud box still
 * being removed), nothing of the account is gone yet, and asking again carries on.
 */
export type DeleteAccountProgress =
  | { finished: true; stopped: StoppedForDeletedAccount }
  | { finished: false; waiting: string | null };

/** What a switch-core says about itself to an authenticated client (CHOO-1865).
 *
 * `version` is null when the server cannot read its own version. Null means
 * unknown and must be rendered as such, never as current. */
export type SwitchServerDeclaration = {
  version: string | null;
  contracts: Record<string, { speaks: number; accepts: number }>;
};

/**
 * One of the signed-in person's API keys (mirrors the gateway `ApiKeyDetail`).
 * `type` is `registration` for a key they made to register agents with,
 * `agent` for one of their agents' own keys, or `bootstrap` for the
 * deployment's seeded registration key. `keyPrefix` is the start of the key's
 * hash, which identifies it without revealing it. `expiresAt` is when the key
 * stops working, or null when it never does (agents' own keys and the
 * bootstrap key, and every key on a server older than key expiry).
 */
export type SwitchApiKey = {
  id: string;
  label: string;
  type: string;
  keyPrefix: string;
  createdAt: string;
  expiresAt: string | null;
};

/** How long a new registration key works: a number of days (1–365), or never. */
export type ApiKeyLifetime = number | 'never';

/** A registration key just made, with its full value. */
export type CreatedRegistrationKey = {
  id: string;
  label: string;
  key: string;
  createdAt: string;
  expiresAt: string | null;
};

/** The authenticated user, as returned by `GET /gateway/auth/me`. */
export type SwitchUser = {
  id: string;
  name: string;
  email: string;
  role: string;
  /**
   * Whether the account has a password of its own to change: false for one
   * made through single sign-on. Absent from a server that does not say.
   */
  hasPassword?: boolean;
  /**
   * What the server declared on this session response.
   *
   * Null when the server predates version disclosure — which is the honest
   * reading, not a defect. This is the only version signal available for a
   * server Switch Console does not manage: `readDeployedVersion` needs host access
   * to read an image tag, so a BYO server used to report nothing at all, ever.
   */
  server: SwitchServerDeclaration | null;
  /**
   * The id this server reports the person's usage under in its product
   * telemetry (`telemetry_user_id`), which Console sends its own events about
   * the server under too; null when the server reports nothing or does not
   * say. A pseudonym, never the account. Absent where a user was not read
   * from `/auth/me`.
   */
  telemetryUserId?: string | null;
};

/** Connection status for a server: whether Switch Console holds a valid session. */
export type ServerConnectionStatus = {
  serverId: string;
  connected: boolean;
  /** The signed-in user when connected; null otherwise. */
  user: SwitchUser | null;
};

export type PasswordLoginParams = {
  serverId: string;
  email: string;
  password: string;
};

export type SignupParams = PasswordLoginParams & {
  /** Omitted to let the server name the account after its email. */
  displayName?: string;
};

/** Whether the server began warming the new account's cloud machine, and why
 * not when it did not. */
export type SignupMachine = {
  status: 'starting' | 'unavailable';
  reason: string | null;
};

/** A created account: signed in, as after a password login. */
export type SignupResult = {
  user: SwitchUser;
  machine: SignupMachine;
};

/** Read-only summary of a remote agent (mirrors the gateway `AgentSummary`). */
export type RemoteAgentSummary = {
  id: string;
  name: string;
  description: string;
  connectorType: string;
  /** Switch user id of the agent's owner, or null for an agent registered
   * before ownership was tracked. The id rather than the name is what an
   * "is this mine" check can be made against. */
  ownerId: string | null;
  ownerName: string | null;
  knownAgentType: string | null;
  /** The agent's known-agent options, including `repo_dir` when the server
   * recorded one. Null for agents registered before the field existed or when
   * the server omits it. */
  knownAgentOptions: Record<string, unknown> | null;
  /** Who may address the agent, or null when it is open to everyone. On the
   * summary as well as the detail, so "which of these agents answers only its
   * owner" is one list read rather than a read per agent. Null also for a
   * server older than the field, which reads the same as open. */
  addressingPolicy: AddressingPolicy | null;
  midTurnDelivery?: 'steer' | 'queue';
  /** Whether the agent's CLI can take a message into a running turn at all:
   * false where `midTurnDelivery` changes nothing, null for an agent of no
   * known provider or a server older than the field. */
  steersMidTurn?: boolean | null;
  /** Absolute URL of the agent's own icon, or null when it has none. Null is
   * the ordinary state rather than an error: the display layer draws a
   * name-derived avatar instead, so the fallback can change without every
   * agent needing rewriting. */
  iconUrl: string | null;
  /** The human label chat platforms render the agent under, or null when it has
   * none and is shown under `name`. Presentation only — `name` remains the key
   * rooms, sessions and lookups are routed by. */
  displayName: string | null;
  createdAt: string;
};

/**
 * What a rename did (`PUT /agents/{id}/name`): the agent as the server now
 * holds it, the name it had, each chat platform that could not be updated yet
 * (the rename stands; the platform catches up when its bridge next starts),
 * and saved templates whose text still names the old name.
 */
export type AgentRenameOutcome = {
  agent: RemoteAgentSummary;
  oldName: string;
  bridgeFailures: string[];
  templatesMentioningOldName: string[];
};

/**
 * What came of giving this user's icon-less agents their generated avatar
 * (CHOO-2171).
 *
 * Reported rather than logged because the app cannot tell the difference on
 * screen: it draws a name-derived avatar for any agent with no stored icon, so
 * a server that rejected every write still looks right here while an older
 * server's chat platforms show a lettered badge.
 */
export type AgentIconBackfill =
  | { kind: 'written'; written: number }
  /** The server has no agent-icon endpoint — it predates the feature. */
  | { kind: 'unsupported' }
  | { kind: 'partial'; written: number; failed: number }
  /** The server disables third-party avatars, so nothing was generated or
   * written — by the operator's own choice, not a failure. */
  | { kind: 'disabled' };

/** Read-only summary of a remote room (mirrors the gateway `RoomSummary`). */
export type RemoteRoomSummary = {
  id: string;
  name: string;
  description: string;
  channelType: string | null;
  agentCount: number;
  bridgeDisplayName: string | null;
  /** Bridge platform type (`slack`, `mattermost`, …) when bridged, else null.
   * Stable key (unlike the user-chosen display name); drives the room icon. */
  bridgeType: string | null;
  /** Native deeplink that opens this room's channel in the messaging app's
   * desktop client (slack://…, mattermost://…), or null when not bridged / the
   * bridge is down / the platform has no scheme. Built server-side. */
  externalChannelUrl: string | null;
  /** Switch user who owns the room — whoever created it. Null for rooms created
   * before ownership was tracked, or auto-created by an inbound bridge channel.
   * Rooms the signed-in user owns stay listed in the sidebar even with no live
   * session, so a room you just made never vanishes on you. */
  ownerId: string | null;
  /** The signed-in user is a member of the room. False from a server that does not say. */
  viewerIsMember: boolean;
  /** The signed-in user is one of the room's room admins. False from a server that does not say. */
  viewerIsRoomAdmin: boolean;
  /** A Switch Console chat: only its members can open it. False from a server that does not say. */
  isConsoleChat: boolean;
  /**
   * The server counts its people as its Switch members (a Console chat on no
   * app), so its count is right even when 0. Absent from a server too old to
   * count a chat's members, whose count for a chat always reads 0.
   */
  peopleAreMembers?: boolean;
  archived: boolean;
  createdAt: string;
  /**
   * When the room last had a message, from any platform, as ISO 8601: what
   * room lists order by. Null when it has had none; absent from an older
   * server.
   */
  lastMessageAt?: string | null;
  /** Who may write to the room, when the server says (see `RoomDetail`); absent from an older server. */
  writeVisibility?: RoomVisibility;
  /**
   * What the signed-in person may do with the room, as the server decides it
   * by the rules its routes enforce. Absent from a server that does not say,
   * where Console works it out the same way (`roomPermissionsFor`).
   */
  serverPermissions?: {
    canWrite: boolean;
    canChangeMembers: boolean;
    /** Bringing agents in: being in the room. */
    canInviteAgents: boolean;
    /** Adding people and attaching resources: being in the room. */
    canAddPeople: boolean;
    canAttach: boolean;
    /** Taking agents out: the room's owner, a room admin or the platform operator. */
    canRemoveMembers: boolean;
    canManage: boolean;
    /** Archiving and unarchiving: the room's owner, a room admin or the platform operator. */
    canArchive: boolean;
    /** Choosing the room's room admins: the room's owner or the platform operator. */
    canManageAdmins: boolean;
    canUnlink: boolean;
  };
  /** The messaging app connection it is on, when the server says (the list does). Unlike
   * the display name, it tells two connections to the same platform apart. */
  bridgeId?: string | null;
  /** The group the room is filed under, when the server says (the list does). */
  groupId?: string | null;
  groupName?: string | null;
  ownerName?: string | null;
  readVisibility?: RoomVisibility;
  /** How many people Switch knows are in the room, when the server says. */
  connectedUserCount?: number;
};

/**
 * One room read on its own (mirrors the gateway `RoomDetail`), for the room's
 * own configuration page.
 *
 * The room list cannot answer this: it carries neither the instructions nor who
 * is in the room, only how many agents there are. Both are read one room at a
 * time because both are what that room's page is for.
 */
export type RemoteRoomDetail = RemoteRoomSummary & {
  /** Room-specific system prompt shown to agents on connect; null when unset. */
  instructions: string | null;
  /** Switch agent ids in the room — every install's agents, not just this one's. */
  agentIds: string[];
  /** Display names of the people in the room, via the messaging app it is
   * bridged to. Empty for an unbridged room, which has no people in it. */
  connectedUserNames: string[];
  /** What deleting the room does to its platform channel when the person asks
   * for it to be retired (it is kept otherwise); null when it has none.
   * Undefined from a server that predates the field, which says nothing about
   * the channel either way. */
  channelOnDelete?: ChannelRetirement | null;
  /** The name of the platform channel the room is linked to, as Switch last saw it; null when it has not. */
  linkedChannelName: string | null;
  /** Who may see the room (see `roomAccessOf`). */
  readVisibility: RoomVisibility;
  /** Grants nothing on a server with room permission tiers, which stores it private. */
  writeVisibility: RoomVisibility;
  /** The group the room is filed under, or null for a standalone room. */
  groupId: string | null;
  groupName: string | null;
  /** The owner's display name, or null when the room has no owner. */
  ownerName: string | null;
  /** The bridge the room is linked through; null for a room with no messaging app. */
  bridgeId: string | null;
  /** The room's room admins, longest-standing first. Empty from a server that predates them. */
  roomAdmins: RemoteRoomAdmin[];
  /** Who the viewer could make a room admin: the Switch users taking part in the
   * room, less its owner and its room admins. Empty unless `canManageAdmins`. */
  roomAdminCandidates: { userId: string; name: string }[];
  /** Each member agent's presence in this room, by agent id: `live`,
   * `awaiting_manual_poll`, `disconnected` or `no_session`. An agent the server
   * says nothing about is missing rather than guessed at. */
  agentStatuses: Record<string, string>;
  /** What each member agent runs with in this room in place of its own
   * settings, by agent id; an agent that runs here as everywhere is missing. */
  agentRoomSettings: Record<string, RoomAgentSettings>;
  /** The member agents whose settings for this room the viewer may change. */
  agentSettingsEditable: string[];
  /** For each of those agents, the advanced settings its provider takes for a room. */
  agentSettingsFields: Record<string, RoomSettingField[]>;
  /** The room's assumable roles, with who holds each. */
  roles: RemoteRoomRole[];
  /** Ids of the member agents told when someone joins the room. */
  joinEventListeners: string[];
  /** The platform's own id for the linked channel; null when unbridged. */
  externalChannelId: string | null;
  /** The room's id on Switch's internal message bus. */
  transportRoomId: string | null;
  /** When the room was archived, or null while it is in use. */
  archivedAt: string | null;
  /** What happens to a message here that tags no agent, and where that
   * comes from. Undefined from a server that predates one routing mode per room. */
  routing?: RoomRouting;
};

/**
 * One of a room's room admins (mirrors the gateway `RoomAdminEntry`): a person
 * in the room its owner, or the platform operator, let change it as the owner does.
 */
export type RemoteRoomAdmin = {
  userId: string;
  /** Null when the server does not know their name. */
  name: string | null;
  /** Who made them one; null once that account is gone. */
  grantedBy: string | null;
  grantedAt: string;
};

/** A change to a room's routing (`PUT /rooms/{id}/routing`). */
export type SetRoomRoutingParams = {
  workspaceId: string;
  roomId: string;
  change: RoomRoutingChange;
};

/** Naming a room's triage agent for Auto-route, or nobody (`PUT /rooms/{id}/auto-route`). */
export type SetRoomTriageAgentParams = {
  workspaceId: string;
  roomId: string;
  agentId: string | null;
};

/** `public` lets every member of the workspace in; `private` only the owner (or the operator). */
export type RoomVisibility = 'public' | 'private';

/**
 * A room's access: who may see it. Changing a room is its owner's (or the
 * operator's) either way, so its write visibility is not read here, and a room
 * once "read & write" or "read only" is public like the rest.
 */
export type RoomAccess = 'public' | 'private';

export function roomAccessOf(read: RoomVisibility): RoomAccess {
  return read === 'private' ? 'private' : 'public';
}

/** What deleting a room does to its platform channel when asked to retire it
 * and all goes to plan (mirrors the gateway's `ChannelRetirement`): archived on Slack and
 * Mattermost, deleted on Discord, left by the bot on Telegram, and kept on
 * Teams, where Switch may not remove it. */
export type ChannelRetirement = 'archived' | 'deleted' | 'left' | 'kept';

/** A message Switch posts to some of a room's agents on a timer (mirrors the
 * gateway's `RoomScheduleDetail`), on behalf of `authorId`: whoever last set
 * what it says or to whom. */
export type RemoteRoomSchedule = {
  id: string;
  authorId: string;
  /** The agent that set it up through its Switch tools, which it is posted as;
   * null for a person, and from a server that predates it. */
  authorAgentId: string | null;
  agentIds: string[];
  text: string;
  /** A five-field cron rule read in `timezone`; null for a one-off. */
  cron: string | null;
  /** The one-off's moment, ISO 8601; null for a recurring schedule. */
  runAt: string | null;
  timezone: string;
  paused: boolean;
  /** Null once a one-off has been sent. */
  nextRunAt: string | null;
  lastRunAt: string | null;
};

/** What a schedule says, to whom and when. Exactly one of `cron` and `runAt`. */
export type RoomScheduleDraft = {
  agentIds: string[];
  text: string;
  cron: string | null;
  runAt: string | null;
  timezone: string;
};

/** What deleting a room did to its platform channel when asked to retire it
 * (mirrors the gateway's `RetireOutcome`). `failed` means the channel is still there and someone has
 * to remove it by hand; `reason` says why. */
export type RetireOutcome = {
  outcome: ChannelRetirement | 'failed';
  reason: string | null;
};

/** The room fields Switch Console can change. Anything omitted is left alone;
 * an empty string clears the field rather than leaving it. */
/** Name a room after the channel it is linked to. */
export type SyncRoomNameParams = { workspaceId: string; roomId: string };
export type SetRoomAgentSettingsParams = {
  workspaceId: string;
  roomId: string;
  agentId: string;
  settings: RoomAgentSettings;
};

export type UpdateRoomParams = {
  workspaceId: string;
  roomId: string;
  name?: string;
  description?: string;
  instructions?: string;
  /** Changing it is for the room's owner (or the platform operator); the server refuses anyone else. */
  readVisibility?: RoomVisibility;
};

/** A role's own fields, as a room defines it. The name is fixed once made. */
export type RoomRoleInput = { name: string; instructions: string; exclusive: boolean };

/**
 * A room a specific agent belongs to, with that agent's presence there (mirrors
 * the gateway `AgentRoomMembership`). Drives the "connect to room" picker at
 * session start and the room-focused sidebar grouping.
 */
export type RemoteAgentRoom = {
  roomId: string;
  roomName: string;
  archived: boolean;
  /** live / no_session / disconnected / awaiting_manual_poll. */
  status: string;
  /** The room-scoped role the agent currently holds, or null. */
  roomRole: string | null;
  /**
   * Whether the agent has had a turn in this room: someone addressed it there
   * and it took the message up. False from a server that does not say.
   */
  answeredHere?: boolean;
};

/** A room group on a server (mirrors the gateway `RoomGroupDetail`). Used to
 * scope an addressing rule by room group. */
export type RemoteRoomGroup = {
  id: string;
  name: string;
};

/**
 * A collaboration bridge configured on a server (mirrors the gateway
 * `BridgeDetail`). Every room Switch Console creates is bridged to one of these, so
 * the humans it is being created for can actually reach it.
 */
export type RemoteBridge = {
  id: string;
  /** Platform key (`slack`, `mattermost`, …) — drives the bridge icon. */
  type: string;
  displayName: string;
  /** Only `active` bridges can back a new room. */
  status: string;
  /** The bridge used when a room is created without naming one. */
  isDefault: boolean;
  /**
   * Whether the deployment registered this bridge itself rather than a person
   * connecting it. Null on a server predating the field, where nothing says
   * either way.
   */
  preconfigured: boolean | null;
  /**
   * Link that opens this bridge's workspace in its messaging app, from the
   * gateway's live adapter. Null when the bridge is not running, the platform
   * offers no such link, or the server predates the field — so treat its
   * absence as "no action to offer", not as an error.
   */
  homeUrl: string | null;
  /**
   * Whether the platform this connection runs on can create a channel at all
   * (e.g. false for Telegram — the Bot API has no such call). Fixed per
   * platform; not something an operator can change. Defaults to true for a
   * server predating the field, matching how every bridge behaved before the
   * capability existed.
   */
  channelCreationSupported: boolean;
  /**
   * Whether this connection may actually be used to create a channel —
   * `channelCreationSupported` ANDed with the operator's own switch for this
   * connection. This is the one callers creating a room should read;
   * `channelCreationSupported` exists only to explain *why* when this is
   * false (a platform ceiling vs. an operator's choice).
   */
  canCreateChannels: boolean;
  /**
   * Why a new channel cannot be made here even though the operator allows it,
   * in the server's words, or null when nothing stands in the way. The server
   * sets it for a Microsoft Teams connection Switch is in no team on, which
   * has no default team to make a channel in. A room form leaves the
   * connection out while it is set. Null on a server predating the field.
   */
  channelCreationBlocker: string | null;
  /**
   * Whether this platform has a user directory Switch can search. False where
   * the only people it can name are the ones who have spoken to it, which is
   * why the "which account is you" step is not offered while connecting one:
   * on a connection nobody has used yet the answer is always nobody. Defaults
   * to true for a server predating the field — every platform Switch bridged
   * before Telegram had one.
   */
  directorySearchSupported: boolean;
  /**
   * What the account search can find a person by on this connection, as its
   * placeholder ("Your name or handle"): only what really matches, so Slack
   * offers email only when the app may read addresses. A server predating
   * the field gets `DEFAULT_DIRECTORY_SEARCH_HINT`, which every platform
   * matches.
   */
  directorySearchHint: string;
  /**
   * Plain-text description of something only the platform's side can fix —
   * the organisation's admin withdrew approval, or blocked the app outright.
   * Shown as a visible warning on the connection regardless of its type. Null
   * when there is nothing to say, which is also what a server predating the
   * field reports.
   */
  attention: string | null;
  /**
   * What resolves `attention` from here, as the server says, for a connection
   * linked as a device of a phone (Signal) whose account has to be linked
   * again: `link_again` on the server's own app, `link_again_own_daemon` on
   * the workspace's own daemon, which links into this connection. Null for
   * anything else — the phone's confirmation or a captcha included, which a
   * new link would not resolve — and on a server predating the field.
   */
  attentionAction: 'link_again' | 'link_again_own_daemon' | null;
  /**
   * The email of the account the connection makes a bot per agent with (a
   * Zulip connection's agent bots owner), shown to a workspace admin; null when
   * it makes none, to anyone else, and from a server predating the field.
   */
  agentBotsOwner: string | null;
  /**
   * True only for a running bridge on Switch's distributed Microsoft Teams
   * app — the one installed by a Microsoft admin approving Switch's own app,
   * rather than a workspace pasting in its own bot credentials. Drives
   * whether the Teams team-placement panel is offered for this connection.
   * False for every other bridge, and for a server predating the field.
   */
  teamPlacementSupported: boolean;
  /**
   * Why no existing chat can be bound to a room by its id on this connection,
   * or null when one can. The server sets it for a connection whose chats
   * arrive only by being connected with a link or code (the Switch Telegram
   * app), which is also what marks the connection that adding a chat adds to.
   * Null on a server predating the field.
   */
  channelIdsRefused: string | null;
  /**
   * Whether a new room here can have a private channel, as the server says.
   * Null on a server predating the field, where Console falls back to what
   * such servers could do: a private channel on every platform but Teams.
   */
  privateChannels: boolean | null;
  /**
   * Whether a private channel here needs the person asking to have linked
   * their account on the platform, which the server names as its owner
   * (Teams). False on a server predating the field.
   */
  privateChannelNeedsLinkedAccount: boolean;
  /**
   * Whether a new public channel here has the person asking put in it, when
   * they have a confirmed linked account on the platform; it is made without
   * them otherwise. False on Teams, and on a server predating the field.
   */
  publicChannelAddsCreator: boolean;
  /** Whether this connection receives its platform's events on an address of
   * its own, which the operator has to give the platform. */
  receivesWebhooks: boolean;
  /** That address, or null where the connection takes none or the server has
   * no public origin configured (`MESSAGING_PUBLIC_URL`) to build it from. */
  webhookUrl: string | null;
  /**
   * The commands a person is told to type here, by command name
   * (`invite-agent`, `link-account`), spelled as this platform takes them,
   * with `{agent}` and `{code}` to fill in. Read through `typedCommand`.
   * Empty on a server predating the field.
   */
  commands: Record<string, string>;
  /**
   * Whether deleting it keeps its rooms in Switch, no longer linked to the
   * platform, with their messages up to then deleted 30 days later, rather
   * than deleting them: a Signal connection made by an earlier release.
   * False on a server predating the field, which deleted them.
   */
  keepsRoomsOnDelete: boolean;
};

/**
 * A platform whose chats are connected one at a time with a link or code from
 * Switch, rather than installed with a consent screen: the Switch Telegram
 * app. `canAddChat` is the server's answer for the signed-in user — an admin
 * connects a workspace's first chat, which creates its connection, and anyone
 * connects more after that.
 */
export type ClaimablePlatform = {
  platform: string;
  /** The workspace already has this platform's connection. */
  connected: boolean;
  canAddChat: boolean;
};

/** What the server's own messaging apps offer the signed-in user. */
export type MessagingApps = {
  /** Platforms installed with a consent screen. Empty for anyone but an admin. */
  installable: string[];
  claimable: ClaimablePlatform[];
  /** Platforms linked as a device of the team's phone (Signal). Empty for anyone but an admin. */
  linkable: string[];
};

/**
 * A one-time way to connect a chat: a link that adds the bot to a group and
 * connects it, the bare code a channel admin posts as `/connect <code>`, and
 * the bot's handle to search for when adding it to a channel. Both work once,
 * for ten minutes.
 */
export type ChatClaim = {
  url: string;
  code: string;
  botHandle: string;
};

/**
 * One chat connected to a claim-based connection. Each is a room, and any
 * member may disconnect one; the connection stays when its last chat goes.
 */
export type ConnectedChat = {
  /** The install's id, which is what disconnecting it names. */
  id: string;
  /** The chat's room name, or null when it has none. */
  name: string | null;
  /** The platform's id for the chat, shown when it has no name. */
  externalId: string;
  connectedAt: string;
};

/**
 * One credential field a bridge type needs, projected from the JSON Schema the
 * gateway derives from the adapter's Pydantic config model.
 *
 * The schema is the server's to define, not Switch Console's: a Slack bridge needs
 * different fields from a Discord one, and a switch-core release can add a
 * field without an app release. So the attach form is generated from this
 * rather than hand-written per platform.
 */
export type BridgeConfigField = {
  key: string;
  label: string;
  description: string | null;
  required: boolean;
  /** Render masked and keep out of logs. Set from the schema's
   * `format: "password"` hint, falling back to a name heuristic. */
  secret: boolean;
  /** The schema's primitive type, so the form renders a control that matches
   * it. A boolean posted as the string the server cannot parse is rejected
   * outright, so this is not only about how it looks. */
  kind: 'string' | 'boolean';
  /** The schema's default, so an untouched field posts what the platform
   * expects rather than nothing. */
  default: string | boolean | null;
};

/** A bridge type registered on a server, with the fields needed to attach one
 * (mirrors the gateway `BridgeTypeInfo`, with its raw JSON Schema flattened
 * into an ordered field list). */
export type RemoteBridgeType = {
  /** Platform key (`slack`, `mattermost`, …). */
  key: string;
  /** How a person names the platform ("Microsoft Teams"), as its adapter
   * declares it. Null from a server predating the field. */
  displayName: string | null;
  /** The platform's page under the messaging-apps docs, or null where the
   * server has none (or predates the field). */
  docsSlug: string | null;
  /** The platform's logo as SVG markup, or null where the server ships none.
   * It comes from the server, so it is drawn as an image, never inlined. */
  iconSvg: string | null;
  /** Whether connections of this type receive events on an address of their
   * own, which the operator has to give the platform. */
  receivesWebhooks: boolean;
  /** For a type that receives webhooks, whether the server has a public
   * address for the platform to send them to; null for a type that receives
   * none, or a server that predates the field. */
  publicAddress: boolean | null;
  fields: BridgeConfigField[];
  /** Whether this platform can create channels at all — read from the
   * adapter class, so it is answerable before any connection of this type
   * exists, which is exactly when the attach form needs it. */
  channelCreationSupported: boolean;
  /** Whether this platform's user directory can be searched — read from the
   * adapter class, so the connect flow can decide whether to offer the
   * link-your-account step for a connection that does not exist yet. */
  directorySearchSupported: boolean;
};

/**
 * Parameters for attaching a collaboration bridge to a server from inside
 * Switch Console (CHOO-1784).
 *
 * `connectionConfig` carries platform credentials — a Slack bot token, a
 * Discord bot token, a Mattermost admin password. It is main-process-only: it
 * goes straight to the server over HTTPS and is never persisted by Switch Console,
 * never logged, and never sent back to the renderer.
 */
export type CreateBridgeParams = {
  workspaceId: string;
  bridgeType: string;
  displayName: string;
  connectionConfig: Record<string, string | boolean>;
  /** Make this the bridge new rooms land on when none is named. */
  setAsDefault: boolean;
  /** Whether this connection may create channels on the platform. The
   * gateway defaults this to true when omitted, but Switch Console always
   * states it explicitly, forced off for a platform that cannot create
   * channels at all — registering `true` there returns 400. */
  channelCreationEnabled: boolean;
};

/**
 * Outcome of attaching a bridge. As with room creation, recoverable gateway
 * failures become variants the modal can say out loud rather than a raw throw.
 *
 * `forbidden` is its own case because it is not a fault the user can fix by
 * editing the form: registering a bridge is admin-only, so a non-admin needs
 * telling that rather than a validation error.
 */
export type CreateBridgeResult =
  | { kind: 'created'; bridge: RemoteBridge }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  /** The server rejected the credentials or the config shape (400/422). */
  | { kind: 'invalid'; message: string }
  | { kind: 'error'; message: string };

/**
 * Parameters for editing an existing bridge's operator-controlled switches
 * (`PATCH /collaborations/{id}`). Only `channelCreationEnabled` is wired up
 * today; leave a field unset to leave it unchanged, matching the gateway's
 * own partial-update contract.
 */
export type UpdateBridgeParams = {
  workspaceId: string;
  bridgeId: string;
  channelCreationEnabled?: boolean;
  /** Connection-config fields to merge into the bridge's stored config: the
   * distributed Teams app's default-team choice (`{ team_id }`), or new tokens
   * for a connection to the workspace's own bot. Left unset, the gateway
   * leaves the stored config untouched. */
  connectionConfig?: Record<string, string>;
};

/** Outcome of editing a bridge. Mirrors {@link CreateBridgeResult}'s recoverable
 * cases: editing is admin-only like registering, so a non-admin gets the same
 * `forbidden` rather than a validation error. */
export type UpdateBridgeResult =
  | { kind: 'updated'; bridge: RemoteBridge }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'invalid'; message: string }
  | { kind: 'error'; message: string };

/** Parameters for disconnecting a bridge from a server
 * (`DELETE /collaborations/{id}`). */
export type DeleteBridgeParams = {
  workspaceId: string;
  bridgeId: string;
};

/**
 * Outcome of disconnecting a bridge.
 *
 * `deleted` means the bridge *and every Switch room that lived on it* are gone
 * — the gateway deletes the rooms first — so this is not the inverse of
 * attaching one, and a caller must have said so before asking.
 *
 * `leftBehind` is what disconnecting left that the server hasn't removed, in
 * its words for the admin (an account on a daemon whose app is turned off
 * here, or one the daemon couldn't load to delete), or null when nothing is.
 *
 * `not-found` is its own case rather than a success: a bridge that is already
 * absent is usually another operator's deletion, and reporting it as done hides
 * a mistyped id just as effectively.
 */
export type DeleteBridgeResult =
  | { kind: 'deleted'; leftBehind: string | null }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'not-found' }
  | { kind: 'error'; message: string };

/**
 * Switch Trust's one server-global guardrails settings row
 * (`GET /trust-settings`). One policy covers the whole deployment, not a
 * workspace, so this has no `workspaceId` the way bridge-shaped types do.
 *
 * The API key is never returned by the gateway — `hasApiKey`/`apiKeyLast4`
 * only confirm one is stored, so a form can show "configured" without ever
 * holding the real value.
 */
export type TrustSettings = {
  endpoint: string;
  /** Null until a policy id has been saved — the check is off until then. */
  policyId: string | null;
  hasApiKey: boolean;
  apiKeyLast4: string | null;
  /** `policyId` and an API key are both set. */
  enabled: boolean;
};

/** Outcome of loading Switch Trust's settings (`GET /trust-settings`).
 * Admin-only (a deployment operator, not a workspace admin), so a signed-in
 * non-operator gets `forbidden` rather than an empty form. */
/** The Switch Trust policy that checks a workspace's messages, as anyone in
 * it may read it (`GET /workspace/guardrails`). Its organization's admins
 * connect it; nobody else changes it. */
export type WorkspaceGuardrails = {
  /** Something checks the workspace's messages. */
  checking: boolean;
  policyId: string | null;
  /** Switch Trust's name for the policy, when it gave one. */
  policyName: string | null;
  /** Where the policy is shown on Switch Trust, when Switch can link there. */
  policyUrl: string | null;
};

export type FetchWorkspaceGuardrailsResult =
  | { kind: 'loaded'; guardrails: WorkspaceGuardrails }
  /** The server predates per-organization guardrails. */
  | { kind: 'unsupported' }
  | { kind: 'unauthenticated' }
  | { kind: 'error'; message: string };

export type FetchTrustSettingsResult =
  | { kind: 'loaded'; settings: TrustSettings }
  /** A server that has each organization set its own policy, which no longer
   * has one for the whole server; `message` is its word on where it went. */
  | { kind: 'moved'; message: string }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

/**
 * Parameters for saving Switch Trust's settings (`PUT /trust-settings`).
 * `apiKey` left unset leaves whatever key is already stored untouched, so
 * resaving the endpoint or policy id doesn't force re-entering the secret.
 */
export type UpdateTrustSettingsParams = {
  serverId: string;
  endpoint: string;
  policyId: string | null;
  apiKey?: string;
};

/** Outcome of saving Switch Trust's settings. Mirrors {@link
 * UpdateBridgeResult}'s recoverable cases. */
export type UpdateTrustSettingsResult =
  | { kind: 'saved'; settings: TrustSettings }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'invalid'; message: string }
  | { kind: 'error'; message: string };

/** Outcome of turning Switch Trust off (`DELETE /trust-settings`). Not
 * `deleted`, since the row's absence is itself a valid, steady state (a
 * deployment that has never configured it) rather than something removed. */
export type ClearTrustSettingsResult =
  | { kind: 'cleared'; settings: TrustSettings }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

/** Outcome of loading a workspace's decision settings. Its admins only, so a
 * member who isn't one gets `forbidden` rather than an empty form. */
export type FetchDecisionSettingsResult =
  | { kind: 'loaded'; settings: DecisionSettings }
  /** The server has no Auto-route, or predates per-workspace decision settings. */
  | { kind: 'unsupported' }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

export type UpdateDecisionSettingsParams = { workspaceId: string; input: DecisionSettingsInput };

/** Outcome of saving a workspace's decision settings: saved, or refused for
 * its values with the server's reason (an own endpoint on a server that takes
 * none, a model named, a bad URL or threshold). */
export type UpdateDecisionSettingsResult =
  | DecisionSaveResult
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

export type TestDecisionSettingsParams = { workspaceId: string; input: DecisionTestInput };

/** Outcome of asking the server to test decision settings. A failed test is
 * still `tested`, with the failure in the outcome; the other kinds are about
 * the request itself. */
export type TestDecisionSettingsResult =
  | { kind: 'tested'; outcome: DecisionTestOutcome }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'invalid'; message: string }
  | { kind: 'error'; message: string };

/** Outcome of loading a workspace's default routing, its admins only. */
export type FetchDefaultRoutingResult =
  | { kind: 'loaded'; routing: DefaultRouting }
  /** The server predates a workspace default. */
  | { kind: 'unsupported' }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

/** A workspace's new default routing: a mode, or null for the server's default. */
export type UpdateDefaultRoutingParams = { workspaceId: string; mode: DefaultRoutingMode | null };

export type UpdateDefaultRoutingResult =
  | { kind: 'saved'; routing: DefaultRouting }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'invalid'; message: string }
  | { kind: 'error'; message: string };

/** A bridged (external) human identity on a server. The `users` dimension of an
 * addressing policy keys off these ids. */
export type RemoteExternalUser = {
  id: string;
  username: string;
};

/**
 * A Switch user who says a platform account is theirs (mirrors the gateway
 * `IdentityClaimant`).
 */
export type IdentityClaimant = {
  userId: string;
  userName: string;
  /** False for a link made before links had to be confirmed. It still counts;
   * its owner is asked to confirm it. True from a server that predates
   * confirming, where every link counts the same. */
  verified: boolean;
};

/** The account-search placeholder for a server that does not say its own:
 * what every platform's search matches. */
export const DEFAULT_DIRECTORY_SEARCH_HINT = 'Your name or handle';

/**
 * Someone found in a messaging platform's own user directory (mirrors the
 * gateway `DirectoryUserSummary`).
 *
 * Switch only records a person once they have spoken, so a freshly connected
 * workspace has nobody to pick from. The directory is the platform's, which is
 * what lets a user claim their account before ever posting.
 */
export type BridgeDirectoryUser = {
  /** The platform's own id (a Slack `U…`, a Mattermost user id). */
  externalUserId: string;
  username: string;
  displayName: string;
  email: string | null;
  /** False when `username` is a handle Switch made up for someone the
   * platform gave none (a Telegram account without a username), so it is not
   * shown as theirs. True for a server predating the field. */
  hasHandle: boolean;
  /** The `ExternalUser` row id when Switch has already seen this person, else
   * null. Present rows are reused on claim rather than duplicated. */
  knownExternalUserId: string | null;
  /** Everyone who has claimed this account. Claiming is not exclusive, so this
   * is information about who else is recognised on the account rather than a
   * reason to stop someone claiming it too. */
  claimedBy: IdentityClaimant[];
};

/**
 * Outcome of searching a bridge's user directory.
 *
 * `unsupported` is its own case rather than an empty list: a platform with no
 * searchable directory (Telegram) answers 501, and the only way forward is to
 * post a message so Switch learns the account exists. Showing "no matches"
 * there would send the user searching harder for something that can never
 * appear.
 */
export type BridgeDirectorySearchResult =
  /**
   * `note` is set when the platform has no searchable directory and the server
   * answered from the accounts it has already seen instead. The results are
   * real but narrower — someone who has never spoken is not among them — so it
   * is shown alongside them, never in their place.
   */
  | { kind: 'results'; users: BridgeDirectoryUser[]; note: string | null }
  /** Only reachable against a switch-core predating the fallback above, which
   * refused the search outright rather than narrowing it. */
  | { kind: 'unsupported'; message: string }
  | { kind: 'bridge-unavailable'; message: string }
  | { kind: 'unauthenticated' }
  | { kind: 'error'; message: string };

/** Claim a platform identity for the signed-in Switch user (CHOO-2137). */
export type ClaimIdentityParams = {
  workspaceId: string;
  bridgeId: string;
  /** The platform's own id, not an `ExternalUser` row id — the row may not
   * exist yet, and the server creates it on demand. */
  externalUserId: string;
  username: string;
};

/**
 * Outcome of claiming an identity. `bridge-unavailable` is the one failure a
 * user can act on: an account Switch has never seen has to be provisioned on
 * the platform's side, which a stopped bridge cannot do.
 *
 * `pending` is a link waiting for the code to be posted from the account
 * (CHOO-3881). `code` is null only if the server issued none, in which case
 * asking for one is the way on. `alreadyLinked` is set when the caller already
 * held an unconfirmed link to the account, which keeps working meanwhile —
 * otherwise the link counts for nothing until confirmed. A server that predates
 * confirming links answers `claimed` straight away.
 */
export type ClaimIdentityResult =
  | { kind: 'claimed'; identity: LinkedIdentity }
  | { kind: 'pending'; pending: PendingIdentity; code: LinkCode | null; alreadyLinked: boolean }
  | { kind: 'bridge-unavailable'; message: string }
  | { kind: 'unauthenticated' }
  | { kind: 'error'; message: string };

/**
 * One messaging account linked to the signed-in user (mirrors the gateway
 * `LinkedIdentity`). Only links that count are listed; one still waiting for
 * its code is a {@link PendingIdentity}.
 *
 * An agent whose addressing policy names its owner is only reachable by that
 * owner over a bridge that appears in this list — which is why the app reads it
 * to warn before a policy seals an agent off from everybody.
 */
export type LinkedIdentity = {
  /** The `ExternalUser` row id; what unclaiming addresses. */
  id: string;
  bridgeId: string;
  bridgeDisplayName: string;
  bridgeType: string;
  externalUserId: string;
  externalUsername: string;
  /** How to name the account when `externalUsername` is a handle Switch made
   * up for someone the platform gave none (a Telegram account without a
   * username): their name as the platform shows it, with `hasHandle` false.
   * Both absent from a server predating them, which means a real handle. */
  externalDisplayName?: string;
  hasHandle?: boolean;
  /** False for a link made before links had to be confirmed: it works, and its
   * owner is asked to confirm it with a code. */
  verified: boolean;
};

/**
 * A messaging account waiting to confirm a link to the signed-in user (mirrors
 * the gateway `PendingIdentity`). It counts for nothing until a code is posted
 * from the account.
 */
export type PendingIdentity = {
  /** The `ExternalUser` row id; what asking for a code and cancelling address. */
  id: string;
  bridgeId: string;
  bridgeDisplayName: string;
  bridgeType: string;
  externalUserId: string;
  externalUsername: string;
  /** How to name the account when `externalUsername` is a handle Switch made
   * up for someone the platform gave none (a Telegram account without a
   * username): their name as the platform shows it, with `hasHandle` false.
   * Both absent from a server predating them, which means a real handle. */
  externalDisplayName?: string;
  hasHandle?: boolean;
  /** Who started the link, when it was someone else (an admin). */
  requestedByName: string | null;
  /** When the last code issued stops working; null when none has been. */
  codeExpiresAt: string | null;
};

/**
 * A one-time code that confirms a link when posted from the account (mirrors
 * the gateway `LinkCode`). The server keeps no copy, so a lost one is replaced
 * rather than shown again.
 */
export type LinkCode = {
  code: string;
  /** ISO timestamp, on the server's clock. */
  expiresAt: string;
  /** How long the code lasts, measured when it was issued. Counting from when
   * it arrived is what keeps a wrong clock on this machine from showing a fresh
   * code as expired. Null from a server that does not send it. */
  expiresInSeconds: number | null;
  /** How to post it on this platform, in Markdown — it differs per platform. */
  instructions: string;
  /** The message to the account issued with this code, which confirms the link
   * with a tap — or why it could not be sent. Null from a server that sends
   * none. */
  prompt: LinkPrompt | null;
};

/**
 * A direct message Switch sends the account when it issues a code (CHOO-4121):
 * three numbers and a "Not me" button. Tapping `number` there confirms the link
 * as posting the code would; tapping another, or "Not me", cancels it. Each new
 * code sends a new message and retires the buttons on the last one.
 */
export type LinkPrompt = {
  /** The one to tap, of the three in the message. */
  number: number;
  /** False when no message went out, leaving the code as the only way. */
  sent: boolean;
  /** Why no message went out, as a sentence to show; null when one did. */
  unavailableReason: string | null;
  /** A web link that opens the message on the platform, so nobody has to go
   * looking for it. Null when none went out, the platform cannot link to it,
   * or the server predates it. */
  link: string | null;
};

/**
 * Why a request about confirming links did nothing. `refused` is the server
 * declining in its own words: there is nothing to act on — the link was
 * confirmed or cancelled meanwhile — or the caller may not do it.
 */
export type LinkRequestFailure =
  | { kind: 'refused'; message: string }
  | { kind: 'unauthenticated' }
  | { kind: 'error'; message: string };

/** Outcome of asking for a fresh link code. */
export type IssueLinkCodeResult = { kind: 'issued'; code: LinkCode } | LinkRequestFailure;

/**
 * Outcome of withdrawing a confirmation that is waiting for its code. Only the
 * request goes: a link that already works stays.
 */
export type CancelLinkRequestResult = { kind: 'cancelled' } | LinkRequestFailure;

/**
 * A link made before links had to be confirmed, as a workspace admin sees it
 * (mirrors the gateway `UnconfirmedLink`). It counts until its owner confirms
 * it, or until an admin requires that they do.
 */
export type UnconfirmedLink = {
  /** The `ExternalUser` row id. */
  id: string;
  externalUserId: string;
  externalUsername: string;
  /** The Switch user who holds the link. */
  userId: string;
  userName: string;
};

/**
 * Outcome of requiring confirmation of a messaging app's older links. `moved`
 * is how many became links waiting for their code; a second run moves none.
 */
export type RequireLinkConfirmationResult =
  | { kind: 'required'; moved: number }
  | LinkRequestFailure;

/**
 * Scoped agent-addressing permissions (CHOO-1585). Each dimension is "*" (any)
 * or an explicit id list ([] = none). A policy with no rules — or a null policy
 * on the agent — means it is open to anyone. `users` ids are ExternalUser ids;
 * `agents` ids are agent ids. Mirrors the gateway/core `AddressingPolicy`.
 */
export type AddressingDimension = '*' | string[];

export type AddressingRule = {
  rooms: AddressingDimension;
  room_groups: AddressingDimension;
  users: AddressingDimension;
  agents: AddressingDimension;
  /**
   * Admit the agent's owner, resolved when the message arrives rather than
   * frozen into the `users` list (CHOO-2137). It survives connecting a new
   * workspace, recreating a bridge, or the agent changing hands — but it can
   * only recognise an owner who has claimed their messaging account, so a rule
   * that names the owner on a platform where they have not admits nobody.
   *
   * Optional because a policy written before the field exists carries no
   * `owner` key; absent reads as false, as it does server-side.
   */
  owner?: boolean;
  /**
   * Admit any agent owned by the same person, resolved on arrival like
   * {@link owner} (CHOO-2137). The owner's manager agent handing work to their
   * worker is the owner acting through a program; naming each one in `agents`
   * would go stale the next time they register one.
   *
   * Optional for the same reason as `owner`: absent reads as false.
   */
  owner_agents?: boolean;
  /**
   * Admit the Switch platform speaking on its own account. Denied
   * by default, even by an open policy, so an agent has to opt in here. A
   * platform message sent on a person's behalf, such as a template kickoff,
   * is judged as that person instead and needs no opt-in.
   *
   * Optional for the same reason as `owner`: absent reads as false.
   */
  platform?: boolean;
};

export type AddressingPolicy = {
  rules: AddressingRule[];
};

/** An agent's addressing policy, and what the signed-in user may do with it. */
export type AgentAddressing = {
  /** Null when the agent is open (no policy set). */
  policy: AddressingPolicy | null;
  /** They may let more people or agents address it: its owner, or a
   * workspace admin when it acts for no person. */
  canWiden: boolean;
};

/**
 * Result of checking whether an agent exists on a chosen server.
 * `found` — the server owns the agent. `not-found` — it doesn't (wrong server
 * or unregistered agent id). `unauthenticated` — not signed in to that server.
 */
export type AgentVerifyResult = 'found' | 'not-found' | 'unauthenticated';

/** Suggested defaults for a new Claude Code agent, derived in the main process
 * from the directory and the OS user (so the name disambiguates which person's
 * Claude Code this is). */
export type AgentDefaults = {
  name: string;
  description: string;
};

/**
 * Whether this Claude Code install can drive the development-channels flag.
 * `anthropic` (Anthropic login / API key) → `channels_enabled = true` →
 * session_addressable. `third-party` (Vertex AI / Bedrock / other) →
 * `channels_enabled = false` → session_passive. There is no safe default; the
 * user must choose, since the wrong value corrupts the agent's room behaviour.
 */
export type AgentProviderKind = 'anthropic' | 'third-party';

/**
 * Parameters to register a brand-new Claude Code agent on a server and write
 * its credentials into the directory's `.claude/settings.local.json`.
 */
export type ProvisionAgentParams = {
  workspaceId: string;
  /** The agent's working directory; the settings file is written here, and it
   * is recorded as `repo_dir` so Console can find the agent on a remote host. */
  dir: string;
  name: string;
  description: string;
  providerKind: AgentProviderKind;
};

/**
 * Parameters to register a brand-new Claude Code agent on a server and write its
 * credentials into a REMOTE working directory's `.claude/settings.local.json`
 * over SSH — the remote-host equivalent of {@link ProvisionAgentParams}. There
 * is no local directory: the agent's config lives entirely on the host.
 */
export type ProvisionRemoteAgentParams = {
  workspaceId: string;
  /** SSH alias of the onboarded host the agent runs on. */
  sshHost: string;
  /** The agent's working directory on the host; the settings file is written
   * here and used as `repo_dir`. */
  remoteRepoDir: string;
  name: string;
  description: string;
  providerKind: AgentProviderKind;
};

/**
 * Outcome of provisioning a new agent. `created` carries the new Switch agent
 * id; the other variants map a recoverable gateway failure to a specific
 * message the modal can act on (re-login, rename) rather than a raw throw. The
 * minted API token is written to disk by the main process and never returned.
 */
/**
 * The recoverable ways minting an identity on the gateway can fail. Separate
 * from {@link ProvisionAgentResult} because provisioning can also fail for
 * reasons the gateway never sees — the working directory, so far — and a caller
 * handling a registration result should not have to consider those.
 */
export type RegisterIdentityFailure =
  | { kind: 'unauthenticated' }
  | { kind: 'name-conflict' }
  | { kind: 'invalid-name'; message: string }
  | { kind: 'error'; message: string };

export type ProvisionAgentResult =
  | { kind: 'created'; agentId: string }
  /** The working directory already holds credentials for this name belonging to
   * the Switch deployment at `endpoint` — another install's agent. Refused
   * before minting, so nothing was created. */
  | { kind: 'credentials-conflict'; endpoint: string }
  /** The working directory already holds credentials for this name on the SAME
   * server, but the agent is unknown to this install — a colleague's agent.
   * Refused before minting to avoid destroying their token (CHOO-2560). */
  | { kind: 'already-configured' }
  | RegisterIdentityFailure;

/**
 * Parameters for creating a room on a server from inside Switch Console
 * (CHOO-1875) — the minimal set that gets a user to a working room. The wider
 * gateway surface (roles, groups, visibility, references, existing-channel
 * binding) stays in the operator web app.
 *
 * A bridge is mandatory: a room nobody can reach from a messaging app is not a
 * useful room, so there is no internal-only path here.
 */
export type CreateRoomParams = {
  workspaceId: string;
  name: string;
  description: string;
  /** Room-specific system prompt shown to agents on connect. Optional. */
  instructions?: string;
  /** The messaging app to bridge the room to, or null for an internal room
   * that people reach from Switch Console's chats. */
  bridgeId: string | null;
  /** Switch agent ids to add as members. May be empty — a room is valid with
   * no agents, and members can be invited later. */
  agentIds: string[];
  /** People to add to the bridged room's channel, by their username on its
   * messaging app. Absent or empty adds nobody; a new private channel gets its
   * creator from the server either way. */
  userNames?: string[];
  /** The bridged room's channel: a new one, or an existing one by its id. Null for a new public one. */
  channel: NewRoomChannel | null;
  /** The group to file the room under, or null for none. */
  groupId: string | null;
  /** Who may see the room, or null to take it from the channel. */
  access: RoomAccess | null;
};

/**
 * Someone Switch knows on a messaging app, who a room there can be given
 * (`GET /collaborations/{id}/users`).
 */
export type BridgePerson = {
  /** Their username on the app: what a room on it is given them by. */
  username: string;
  externalUserId: string;
  /** The Switch users who linked this account and confirmed it from it. */
  linkedUserIds: string[];
  /** The first of those users' names, to show beside the username; null when nobody has. */
  linkedName: string | null;
  /** When Switch first saw the account; null on a server predating the field. */
  firstSeenAt: string | null;
  /** How to name them where `username` is a handle Switch made up (a
   * Telegram account without a username), with `hasHandle` false. Absent
   * from a server predating them, which means a real handle. */
  displayName?: string;
  hasHandle?: boolean;
};

/** A bridged room's channel, as the New room dialog asks for it. */
export type NewRoomChannel =
  | { kind: 'new'; private: boolean }
  | { kind: 'existing'; externalChannelId: string };

/**
 * Outcome of creating a room. `created` carries the new room; every other
 * variant maps a recoverable gateway failure onto something the modal can say
 * out loud, rather than a raw throw or a silent no-op.
 *
 * `bridge-unavailable` is its own case because it is the one failure a user can
 * act on directly (start the bridge, or pick another) — the gateway reports an
 * unknown bridge id and a stopped bridge identically, as a 400.
 */
export type CreateRoomResult =
  | { kind: 'created'; room: RemoteRoomSummary }
  | { kind: 'unauthenticated' }
  | { kind: 'bridge-unavailable'; message: string }
  | { kind: 'invalid'; message: string }
  | { kind: 'error'; message: string };

/**
 * A role defined in a room — an assumable instruction bundle (mirrors the
 * gateway `RoomRoleDetail`). Offered when starting a session connected to a
 * room so the agent can assume a specific role on connect.
 */
export type RemoteRoomRole = {
  name: string;
  instructions: string;
  /** Exclusive roles can be held by at most one agent at a time. */
  exclusive: boolean;
  /** Display names of agents currently holding the role (empty if free). */
  heldBy: string[];
};

/**
 * Whether a bridge is backed by a live messaging-app install, which decides
 * what disconnecting it does to its rooms. `unknown` when the server could
 * not be asked (an older server answers `not-installed`).
 */
export type BridgeInstallState = 'installed' | 'not-installed' | 'unknown';

// ── Microsoft Teams team placement ──────────────────────────────────────────

/**
 * One Microsoft Teams team, from the distributed Teams app's own view of the
 * organisation (mirrors the gateway `TeamsTeamSummary`).
 */
export type TeamsTeam = {
  teamId: string;
  name: string;
  /** Whether Switch's app is already added to this team; null when the
   * team's apps could not be read (archived, being deleted, restricted). */
  hasSwitch: boolean | null;
  /** Whether this is the bridge's default team — the one a channel lands in
   * when a room is created without naming one. At most one team is default,
   * and only a team with `hasSwitch` can be. */
  isDefault: boolean;
};

/**
 * Outcome of reading a distributed Teams bridge's team placement
 * (`GET /collaborations/{id}/teams`, admin-only).
 *
 * The failure cases mirror what only this call's host — a running distributed
 * Teams bridge talking to Microsoft Graph — can refuse: `not-distributed-teams`
 * is a bridge this never applies to (a server older than the feature, or a
 * bridge `team_placement_supported` already said no about), `not-running` is
 * the bridge being stopped right now, and `microsoft-refused` is Graph itself
 * declining the request, in its own words.
 */
export type TeamsTeamsResult =
  | {
      kind: 'listed';
      teams: TeamsTeam[];
      /** Redundant with `teams[].isDefault`, carried separately so "no default
       * chosen yet" (null) is distinguishable without scanning the list. */
      defaultTeamId: string | null;
      /** Whether Switch's distributed app is in this organisation's own app
       * catalogue yet. False until a Teams admin uploads the package by hand. */
      inCatalog: boolean;
      /** Why the app is not catalogued yet, as a sentence — present only when
       * `inCatalog` is false. */
      catalogProblem: string | null;
    }
  | { kind: 'not-distributed-teams' }
  | { kind: 'not-running'; message: string }
  | { kind: 'microsoft-refused'; message: string }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

/**
 * Outcome of adding Switch's distributed app to a team
 * (`POST /collaborations/{id}/teams/{teamId}`, admin-only). `not-in-catalog` is
 * its own case because it is the one failure with a next step: save the
 * package and have a Teams admin upload it by hand.
 */
export type AddTeamsTeamResult =
  | { kind: 'added' }
  | { kind: 'not-in-catalog'; message: string }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

/** Outcome of removing Switch's distributed app from a team
 * (`DELETE /collaborations/{id}/teams/{teamId}`, admin-only). */
export type RemoveTeamsTeamResult =
  | { kind: 'removed' }
  | { kind: 'unauthenticated' }
  | { kind: 'forbidden' }
  | { kind: 'error'; message: string };

// ── Messaging-app installs ──────────────────────────────────────────────────

/**
 * One OAuth-consent install of a deployment's own messaging app into a
 * workspace (mirrors the gateway `MessagingAppInstallSummary`). The bridge it
 * backs is deleted the ordinary way; the install itself — the organisation-side
 * registration that keeps Switch able to listen there at all — is only ended
 * by name, which is what `endedAt === null` installs are for finding.
 */
export type MessagingAppInstall = {
  id: string;
  platform: string;
  externalWorkspaceId: string;
  status: string;
  /** The platform's own spelling of what was granted, kept verbatim — the
   * server stores and sends it as one string, not a list Switch parses. */
  scopes: string;
  /** The bridge this install backs, or null if none was ever created (or it
   * was deleted without ending the install, leaving the install orphaned). */
  bridgeId: string | null;
  installedAt: string;
  /** Null while the install is still active. */
  endedAt: string | null;
};

/** The kinds of library item a room can have attached. */
export type RoomResourceKind = 'references' | 'documents' | 'packages';

/** A library item as a room lists it, or as the library offers it for attaching. */
export type RoomResource = {
  id: string;
  kind: RoomResourceKind;
  name: string;
  description: string;
  /** A reference's type as people read it ("GitHub"); null for anything else. */
  typeLabel: string | null;
  /** A reference's links; empty for anything else. */
  urls: string[];
  /** A document written in the room by one of its agents, rather than one from the library. */
  roomScoped: boolean;
  /** The agent that wrote a room-scoped document, when the server says. */
  createdByAgentName: string | null;
  /** The packages this came in with, by id: attached through them rather than on its own. */
  packageIds: string[];
  /** Whether the viewer may delete this room-scoped document, when the server says. */
  canRemove?: boolean;
  /** A document's content, when the listing carried it (a room's documents do). */
  content?: string;
  /** Who owns it, and whether everyone may read it, for working out if the viewer may open its own page. */
  ownerId: string | null;
  readVisibility: 'public' | 'private';
  /**
   * Whether the viewer may open it, when the server says (a room's packages:
   * one its owner attached privately is still listed to every reader).
   */
  canRead?: boolean;
};

/** A document read in full, through the room it is attached to. */
export type RoomDocumentContent = {
  id: string;
  name: string;
  description: string;
  content: string;
};

/** Another room this room points at, and why. */
export type LinkedRoom = { roomId: string; name: string; description: string; label: string };
