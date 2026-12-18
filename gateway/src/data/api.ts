import {
  type DecisionSettingsJson,
  type DecisionTestJson,
  type DefaultRoutingJson,
  decisionRefusalFromBody,
  decisionSettingsBody,
  decisionSettingsFromJson,
  decisionTestOutcomeFromJson,
  defaultRoutingFromJson,
} from "@switch-console/chat-ui/client/decision-routing-wire";
import type { RoomAutoRouteJson, RoomRoutingJson } from "@switch-console/chat-ui/client/room-settings-client";
import {
  zulipAccountBody,
  zulipAccountCheckedFromJson,
  zulipAgentBotsBody,
  zulipBotBody,
  zulipBotCheckedFromJson,
  zulipServerBody,
  zulipServerInfoFromJson,
} from "@switch-console/chat-ui/client/zulip-setup-wire";
import type {
  AgentSecret,
  AgentSecretDelivery,
  AgentSecretGrant,
  AgentSecretRequest,
  SecretDelivery,
  SecretExpiryChange,
} from "@switch-console/chat-ui/contracts/agent-secrets";
import type { CustomConnectorFacts } from "@switch-console/chat-ui/contracts/connectors";
import type { SealedLogin } from "@switch-console/chat-ui/model/seal-login";
import type { SecretScope } from "@switch-console/chat-ui/model/seal-secret";
import type {
  ZulipAccount,
  ZulipAccountChecked,
  ZulipAccountToCheck,
  ZulipBot,
  ZulipBotChecked,
  ZulipServerInfo,
} from "@switch-console/chat-ui/contracts/switch-servers";
import type {
  CustomConnectorAuth,
  CustomConnectorEdit,
  CustomInspection,
  CustomLinks,
  CustomTestResult,
  CustomTool,
  NewCustomConnector,
} from "@switch-console/chat-ui/model/custom-connectors";
import type {
  DecisionSaveResult,
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
  DefaultRouting,
} from "@switch-console/chat-ui/contracts/decision-routing";
import type {
  LicenseAcceptance,
  LicenseText,
  TeamSurvey,
  TeamSurveyAnswers,
} from "@switch-console/chat-ui/contracts/onboarding";
import type {
  RoomAgentSettings,
  RoomSettingField,
} from "@switch-console/chat-ui/model/room-agent-settings";
import type { DefaultRoutingMode } from "@switch-console/chat-ui/contracts/room-settings";
import { type FeatureFlagState, type FeatureFlags, featureFlagsFrom } from "./featureFlags";
import { LONG_REQUEST_TIMEOUT_MS, gatewayFetch } from "./gatewayFetch";
import { BULK_ROOMS_MAX, ROOM_USERS_MAX, inChunks } from "./inBatches";
import { learnTelemetryEnabled } from "../telemetry/report";
import { signUpReferral } from "../telemetry/referral";

const BASE = "/gateway";

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await gatewayFetch(`${BASE}${path}`, init);
  if (!res.ok) throw await failure(res);
  return (await res.json()) as T;
}

// ── Types ────────────────────────────────────────────────────────────────────

export interface RoomSummary {
  id: string;
  name: string;
  description: string;
  channel_type: string | null;
  admin_mode: boolean;
  agent_count: number;
  connected_user_count: number;
  connected_user_names: string[];
  bridge_id: string | null;
  bridge_display_name: string | null;
  // The messaging app's platform ("slack", "mattermost"), unlike the name its
  // admin chose for it; null when the room has no channel.
  bridge_type: string | null;
  group_id: string | null;
  group_name: string | null;
  owner_id: string | null;
  owner_name: string | null;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  created_at: string;
  // When its newest message was sent; null when it has none. Absent from
  // servers that predate it.
  last_message_at?: string | null;
  archived: boolean;
  // The viewer takes part in it: owns it, is in it (in Switch Console or
  // through a platform account they claimed), or owns an agent in it.
  viewer_is_member: boolean;
  // The viewer is one of the room's room admins: its owner, or a workspace
  // admin, made them one. Absent from servers that predate room admins.
  viewer_is_room_admin?: boolean;
  // Made in Switch Console as a chat: its people are its members, named by
  // their Switch name, rather than accounts on a messaging app. Absent from
  // servers that predate it.
  is_console_chat?: boolean;
  // What the viewer may do, as the server's room policy decides it.
  // `can_write` (owner, room admin or the platform operator) covers the
  // room's settings, roles, group and linked rooms; `can_manage` (owner or
  // the platform operator) covers its access and deleting it; `can_archive`
  // (owner, room admin or the platform operator) covers archiving it, and is
  // absent from servers that predate room admins, which read it from
  // `can_manage`; `can_manage_admins` (owner or the platform operator) covers
  // choosing its room admins. `can_attach`, `can_invite_agents` and
  // `can_add_people` (anyone in the room) cover attaching resources and
  // adding agents and people, though each agent's own "who can address me"
  // setting can still refuse a particular one;
  // `can_remove_members` (owner, room admin or the platform operator) covers
  // taking them out, and neither membership flag is set on a direct or group
  // chat. A person may also take out their own agent. `can_unlink` (owner,
  // room admin or the platform operator) covers unlinking a reference,
  // document or package; a resource's own owner may also unlink theirs while
  // in the room. `can_transfer` (managing it, and never for a chat) covers
  // handing it to someone else.
  can_write: boolean;
  can_manage: boolean;
  can_archive?: boolean;
  can_manage_admins?: boolean;
  can_attach: boolean;
  can_invite_agents: boolean;
  can_add_people: boolean;
  can_remove_members: boolean;
  can_unlink: boolean;
  can_transfer: boolean;
}

/** Whether the viewer may archive or unarchive the room. Servers that
 * predate room admins send no `can_archive`, and archiving took managing it. */
export function canArchiveRoom(room: RoomSummary): boolean {
  return room.can_archive ?? room.can_manage;
}

export interface AgentSuspension {
  suspended_at: string;
  reason: string | null;
  by_role: 'owner' | 'admin' | 'operator';
  // Suspended because its owner's account is.
  with_owner: boolean;
}

export interface AgentSummary {
  // Null unless the agent is suspended; then it is refused everything.
  suspension: AgentSuspension | null;
  id: string;
  name: string;
  // The label people read ("Notes Helper"); null when none was chosen and the
  // name is shown instead.
  display_name: string | null;
  // The agent's picture; null for none. Absent from servers that predate it.
  icon_url?: string | null;
  description: string;
  connector_type: string;
  connection_model: string | null;
  tool_count: number;
  model_count: number;
  owner_id: string | null;
  owner_name: string | null;
  // How it is set up on its owner's machine: null to anyone who may not
  // manage it (`can_manage`), as `known_agent_options` is.
  oauth_client_id: string | null;
  created_at: string;
  parent_agent_id: string | null;
  known_agent_type: string | null;
  known_agent_options: Record<string, unknown> | null;
  // What the caller may do to the agent, as the server decides it.
  // `can_manage` (its owner or the platform operator) covers its options,
  // icon, display name, description, who may address it, and transferring
  // it. `can_delete` (its owner, a workspace or org admin, or the platform
  // operator) covers deleting it.
  can_manage: boolean;
  // Renaming it: managing it, and neither a sub-agent nor a parent of one.
  can_rename: boolean;
  // Editing its options: managing it, and Switch Console running it from an
  // agent type it knows, which is where its options come from.
  can_edit_options: boolean;
  can_transfer: boolean;
  // Deleting it: its owner, a workspace or org admin, or the platform
  // operator.
  can_delete: boolean;
  // Why it cannot be handed to someone else, for whoever manages it; null
  // when it can, or when they could not anyway.
  transfer_blocked_reason: string | null;
}

/** A row of the agent list: the summary, with where the agent stands now.
 * Only the list sends these. */
export interface AgentListEntry extends AgentSummary {
  // `not_tracked`: an agent that only polls, which holds nothing Switch can
  // see between polls.
  status: "online" | "offline" | "not_tracked";
  // The device a managed agent is placed on, named to its owner and to
  // workspace admins; null when it is placed on none, and for anyone else.
  device: AgentDevice | null;
}

export interface AgentDevice {
  id: string;
  name: string;
  // Whose device it is: two people's devices can share a name, as every
  // Switch Cloud device does.
  owner_name: string;
  // Removed from Switch: the agent stays placed on it, and runs nowhere,
  // until its owner moves it.
  removed: boolean;
}

export interface AgentToolSummary {
  name: string;
  description: string;
}

export interface AgentModelSummary {
  name: string;
  description: string;
}

export interface AgentRoomMembership {
  room_id: string;
  room_name: string;
  archived: boolean;
  status: string;
  room_role: string | null;
}

export interface AgentSessionDetail {
  room_id: string | null;
  room_name: string | null;
  // `heartbeat` / `explicit` (a session row), `connection` (the agent's own
  // connection) or `controller` (run by the agent controller it is placed on).
  lifecycle: string;
  state: string;
  last_seen_at: string;
  // The agent controller running it, for a `controller` session, named to
  // whoever may manage the agent; else null.
  controller_id: string | null;
}

export interface AgentDetail extends AgentSummary {
  agent_type: string;
  integration_profile: Record<string, unknown>;
  tools: AgentToolSummary[];
  models: AgentModelSummary[];
  rooms: AgentRoomMembership[];
  sessions: AgentSessionDetail[];
  children: AgentSummary[];
  addressing_policy: AddressingPolicy | null;
  /**
   * Whether the agent may act on its owner's agent management: list the
   * owner's machines and managed agents, and create managed agents on them.
   * Only the owner changes it.
   */
  can_manage_agents: boolean;
  /**
   * What a message sent while the agent works does: "steer" hands it to the
   * running turn where its sender may, "queue" always waits. Absent from a
   * server that predates it.
   */
  mid_turn_delivery?: "steer" | "queue";
  // Whether the agent's CLI can take a message into a running turn at all:
  // false where `mid_turn_delivery` changes nothing, null for an agent of no
  // known provider, absent from a server that predates it.
  steers_mid_turn?: boolean | null;
  // Its owner's alone: letting it manage their agents, and granting it their
  // service connections (only where the server runs them, and only to an
  // agent run from a known agent type). Seeing and removing the grants it
  // has needs only ownership.
  can_change_manage_agents: boolean;
  can_grant_services: boolean;
  // Its owner's alone: letting more people or agents address it. Whoever has
  // `can_manage` may still narrow who can.
  can_widen_addressing: boolean;
}

// Scoped agent-addressing permissions (CHOO-1585). Each dimension is "*" (any)
// or an explicit id list ([] = none). A policy with no rules (or a null
// addressing_policy) means the agent is open to anyone. `users` ids are
// ExternalUser ids (bridged human identities); `agents` ids are agent ids.
export type AddressingDimension = "*" | string[];

export interface AddressingRule {
  rooms: AddressingDimension;
  room_groups: AddressingDimension;
  users: AddressingDimension;
  agents: AddressingDimension;
  // Symbolic subjects, resolved when a message arrives. Absent reads as
  // false, as it does server-side.
  owner?: boolean;
  owner_agents?: boolean;
  // Admit the Switch platform on its own account. Denied by default even for
  // an open policy. A platform message sent for a person is judged as that
  // person instead.
  platform?: boolean;
}

export interface AddressingPolicy {
  rules: AddressingRule[];
}

export interface BridgeInstallLink {
  key: string;
  label: string;
  description: string;
  url: string;
}

export interface BridgeDetail {
  bridge_id: string;
  bridge_type: string;
  display_name: string;
  status: string;
  agent_greetings_enabled: boolean;
  // Whether the platform can create channels at all. Fixed per platform —
  // not something an operator can change.
  channel_creation_supported: boolean;
  // Whether this operator has allowed this connection to create channels.
  // Only meaningful when channel_creation_supported is true.
  channel_creation_enabled: boolean;
  // Why a new channel cannot be made here yet even so — a Teams connection
  // with no default team — or null. Absent on an older server.
  channel_creation_blocker?: string | null;
  // Why no existing channel can be linked by id on this connection, or null
  // when one can — the Switch Telegram app, whose chats come from connecting.
  channel_ids_refused?: string | null;
  // Whether a new room here can have a private channel, and whether that needs
  // the person asking to have linked their account there (Teams names them its
  // owner). Absent on an older server.
  private_channels_supported?: boolean;
  private_channel_needs_linked_account?: boolean;
  public_channel_adds_creator?: boolean;
  room_count: number;
  created_at: string;
  // Empty for platforms whose app is installed through their own admin UI.
  install_links?: BridgeInstallLink[];
  // What those links do not cover — chats that have to be joined by hand.
  install_note?: string | null;
  // Something only the platform's side can fix, found while the bridge runs —
  // an approval withdrawn, the app blocked by the organisation's admin — in
  // plain words for a banner on the connection. Null while nothing is known
  // to be wrong, or the bridge is not running.
  attention: string | null;
  // The email of the account the connection makes a bot per agent with (a
  // Zulip connection's agent bots owner), for a workspace admin. Null when it
  // makes none, or to anyone else.
  agent_bots_owner: string | null;
  // Whether the workspace chooses, here, which of the platform's teams the
  // connection's app is in (the distributed Teams app). False while the
  // bridge is not running.
  team_placement_supported: boolean;
  // What the caller may do to the connection: change it, and delete it. A
  // connection an install holds is refused at the time, with the reason.
  can_manage: boolean;
  can_delete: boolean;
  // The app new rooms use when none is named.
  is_default: boolean;
  // Opens the app's workspace in the platform itself. Null when the bridge is
  // not running or the platform has no such link.
  home_url: string | null;
  // Whether the platform delivers this app's events to an address of its
  // own, and that address. Null where Switch's configuration has no public
  // address to give it.
  receives_webhooks: boolean;
  webhook_url: string | null;
  // Whether the platform's user directory can be searched. Where it cannot
  // (Telegram), only people who have written in a connected chat can be
  // found.
  directory_search_supported: boolean;
  // What the account search can find a person by here, as its placeholder
  // ("Your name or handle"): only what really matches.
  directory_search_hint: string;
}

export interface ExternalUserSummary {
  id: string;
  bridge_id: string;
  external_user_id: string;
  external_username: string;
}

// ── Rooms ────────────────────────────────────────────────────────────────────

export interface RoomRoleSpec {
  name: string;
  instructions: string;
  exclusive: boolean;
}

export interface RoomRoleDetail extends RoomRoleSpec {
  // Agent names currently holding the role (live lease). Empty if free; a
  // shared (non-exclusive) role may have several concurrent holders.
  held_by: string[];
}

/** One of a room's room admins. `name` is null when the account has no name
 * to show; `granted_by` is who made them one, null once that account is gone. */
export interface RoomAdminEntry {
  user_id: string;
  name: string | null;
  granted_by: string | null;
  granted_at: string;
}

/** A Switch user who takes part in a room. */
export interface RoomPerson {
  user_id: string;
  name: string;
}

export interface RoomDetail extends RoomSummary {
  /** The room's channel on its messaging app, where Switch knows how to link to it; absent from older servers. */
  external_channel_url?: string | null;
  /** The channel's name on its messaging app; absent from older servers. */
  linked_channel_name?: string | null;
  transport_room_id: string;
  /** @deprecated Alias of `transport_room_id`, carried for the compatibility window. */
  matrix_room_id: string;
  external_channel_id: string | null;
  instructions: string | null;
  observe_config: Record<string, unknown> | null;
  agent_ids: string[];
  agent_statuses: Record<string, string>;
  // What each agent runs with in this room in place of its own settings, by
  // agent id; absent from a server that predates it.
  agent_room_settings?: Record<string, RoomAgentSettings>;
  agent_settings_editable?: string[];
  agent_settings_fields?: Record<string, RoomSettingField[]>;
  roles: RoomRoleDetail[];
  // Agent ids configured to receive room_join and room_leave events in this room.
  join_event_listeners: string[];
  archived_at: string | null;
  // What deleting the room can do to its platform channel, as that platform's
  // bridge declares it; null when the room has no channel.
  channel_on_delete: ChannelRetirement | null;
  /** Absent on servers that predate decision routing, and null on a server
   * with it switched off. Read beside `routing` for whether Auto-route can act. */
  auto_route?: RoomAutoRouteJson | null;
  /** What happens to a message that tags no agent, and where that comes
   * from. Absent on servers that predate one routing mode per room. */
  routing?: RoomRoutingJson | null;
  /** The room's room admins, longest-standing first. Absent on servers that
   * predate room admins. */
  room_admins?: RoomAdminEntry[];
  /** Who the viewer could make a room admin: the workspace members in the
   * room other than its owner and its room admins. Filled only when
   * `can_manage_admins`; absent on servers that predate it. */
  room_admin_candidates?: RoomPerson[];
}

/** What deleting a room does to its platform channel when asked to: archived
 * on Slack and Mattermost, deleted on Discord, left by the bot on Telegram,
 * and kept on Teams, where Switch may not remove it. */
export type ChannelRetirement = "archived" | "deleted" | "left" | "kept";

/** What deleting a room did to its platform channel. `failed` means the
 * channel is still there and someone has to remove it by hand; `reason`
 * says why. */
export interface RetireOutcome {
  outcome: ChannelRetirement | "failed";
  reason: string | null;
}

export interface CreateRoomInput {
  name: string;
  description: string;
  instructions?: string | null;
  channel_type?: string;
  agent_ids?: string[];
  agent_names?: string[];
  // Per-agent opt-in: ids (subset of agent_ids) whose subagents to also add.
  include_subagents_for?: string[];
  // Per-agent opt-in: ids (subset of agent_ids) that should receive room_join and room_leave
  // events in this room.
  join_event_listeners?: string[];
  user_names?: string[];
  bridge_id?: string | null;
  // With no bridge_id the server uses the default bridge; this asks for a
  // room with no external channel instead.
  internal_only?: boolean;
  external_channel_id?: string | null;
  group_id?: string | null;
  // Left out, the room takes it from its channel: a private channel makes a
  // private room, anything else a public one.
  read_visibility?: "public" | "private";
  roles?: RoomRoleSpec[];
}

export interface UpdateRoomInput {
  name?: string;
  description?: string;
  instructions?: string | null;
  admin_mode?: boolean;
  read_visibility?: "public" | "private";
}

/** A failed gateway call that keeps what the server said: the status, for
 * callers that branch on it, and `detail` as sent. `message` is `detail`
 * rendered as text. */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;
  readonly code: string | null;

  constructor(status: number, detail: unknown, message: string, code: string | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.code = code;
  }
}

/** FastAPI's `detail` is a string for HTTPException, an array of validation
 * objects for a 422, and an object for the structured errors (tenant
 * resolution's `{error, message, ...}`). Render all three as text so no error
 * surfaces as "[object Object]". */
export function errorText(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((d) => (d && typeof d === "object" && "msg" in d ? String(d.msg) : null))
      .filter((m): m is string => m !== null);
    if (msgs.length > 0) return msgs.join("; ");
  }
  if (detail && typeof detail === "object") {
    const record = detail as Record<string, unknown>;
    if (typeof record.message === "string") return record.message;
    if (typeof record.error === "string") return record.error;
  }
  return fallback;
}

/** The error a failed answer carries: its status, and the server's reason
 * as text. */
async function failure(res: Response): Promise<ApiError> {
  const payload = await res.json().catch(() => null);
  const detail = payload?.detail ?? null;
  const code = typeof payload?.code === "string" ? payload.code : null;
  return new ApiError(res.status, detail, errorText(detail, `${res.status} ${res.statusText}`), code);
}

async function jsonRequest<T>(
  path: string,
  method: string,
  body?: unknown,
): Promise<T> {
  const res = await gatewayFetch(`${BASE}${path}`, {
    method,
    headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as T;
}

// For a mutation whose success response carries no body (204 No Content):
// `jsonRequest` would fail calling `.json()` on it, so this skips that parse
// on success and only reads a body back on failure, where FastAPI puts one.
async function noContentRequest(path: string, method: string): Promise<void> {
  const res = await gatewayFetch(`${BASE}${path}`, { method });
  if (!res.ok) throw await failure(res);
}

export async function fetchRooms(
  search?: string,
  includeArchived?: boolean,
): Promise<RoomSummary[] | null> {
  const params = new URLSearchParams();
  if (search) params.set("search", search);
  if (includeArchived) params.set("include_archived", "true");
  const q = params.toString();
  return fetchJson<RoomSummary[]>(`/rooms${q ? `?${q}` : ""}`);
}

/** The rooms the Rooms list opens on (archived ones left out), throwing
 * rather than answering null so a failure can say why. */
export async function loadRooms(): Promise<RoomSummary[]> {
  return jsonRequest<RoomSummary[]>("/rooms", "GET");
}

/** Every room the viewer may read, archived ones included, throwing rather
 * than answering null so a failure can say why. */
export async function loadRoomsWithArchived(): Promise<RoomSummary[]> {
  return jsonRequest<RoomSummary[]>("/rooms?include_archived=true", "GET");
}

export async function fetchRoom(roomId: string): Promise<RoomDetail | null> {
  return fetchJson<RoomDetail>(`/rooms/${roomId}`);
}

export async function createRoom(input: CreateRoomInput): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>("/rooms", "POST", input);
}

export interface ExportYamlToggles {
  agents?: boolean;
  users?: boolean;
  references?: boolean;
  docs?: boolean;
  roles?: boolean;
}

export async function exportRoomYaml(
  roomId: string,
  toggles: ExportYamlToggles = {},
): Promise<string> {
  const params = new URLSearchParams();
  for (const key of ["agents", "users", "references", "docs", "roles"] as const) {
    if (toggles[key] === false) params.set(key, "false");
  }
  const q = params.toString();
  const res = await gatewayFetch(
    `${BASE}/rooms/${roomId}/yaml${q ? `?${q}` : ""}`,
    { credentials: "include" },
  );
  if (!res.ok) throw await failure(res);
  return res.text();
}

export async function updateRoom(
  roomId: string,
  input: UpdateRoomInput,
): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}`, "PATCH", input);
}

export async function fetchRoomRoles(
  roomId: string,
): Promise<RoomRoleDetail[] | null> {
  return fetchJson<RoomRoleDetail[]>(`/rooms/${roomId}/roles`);
}

export async function createRoomRole(
  roomId: string,
  input: RoomRoleSpec,
): Promise<RoomRoleDetail[]> {
  return jsonRequest<RoomRoleDetail[]>(`/rooms/${roomId}/roles`, "POST", input);
}

export async function updateRoomRole(
  roomId: string,
  name: string,
  input: { instructions?: string; exclusive?: boolean },
): Promise<RoomRoleDetail[]> {
  return jsonRequest<RoomRoleDetail[]>(
    `/rooms/${roomId}/roles/${encodeURIComponent(name)}`,
    "PATCH",
    input,
  );
}

export async function deleteRoomRole(
  roomId: string,
  name: string,
): Promise<RoomRoleDetail[]> {
  return jsonRequest<RoomRoleDetail[]>(
    `/rooms/${roomId}/roles/${encodeURIComponent(name)}`,
    "DELETE",
  );
}

export async function archiveRoom(roomId: string): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/archive`, "POST");
}

export async function unarchiveRoom(roomId: string): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/unarchive`, "POST");
}

export async function fetchRoomAdmins(roomId: string): Promise<RoomAdminEntry[] | null> {
  return fetchJson<RoomAdminEntry[]>(`/rooms/${roomId}/admins`);
}

/** Make a person in the room one of its room admins. The server refuses
 * (400, with its reason) anyone who can't be one. */
export async function addRoomAdmin(roomId: string, userId: string): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(
    `/rooms/${roomId}/admins/${encodeURIComponent(userId)}`,
    "PUT",
  );
}

/** Take someone off the room's room admins, or step down as one. */
export async function removeRoomAdmin(roomId: string, userId: string): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(
    `/rooms/${roomId}/admins/${encodeURIComponent(userId)}`,
    "DELETE",
  );
}

export async function updateRoomObserve(
  roomId: string,
  config: Record<string, unknown>,
): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/observe`, "PUT", {
    observe_config: config,
  });
}

export async function addRoomAgents(
  roomId: string,
  agentIds: string[],
  includeSubagentsFor?: string[],
): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/agents`, "POST", {
    agent_ids: agentIds,
    include_subagents_for:
      includeSubagentsFor && includeSubagentsFor.length > 0
        ? includeSubagentsFor
        : undefined,
  });
}

export async function removeRoomAgent(
  roomId: string,
  agentId: string,
): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/agents/${agentId}`, "DELETE");
}

export async function setRoomAgentJoinEvents(
  roomId: string,
  agentId: string,
  receivesJoinEvents: boolean,
): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/agents/${agentId}`, "PATCH", {
    receives_join_events: receivesJoinEvents,
  });
}

// One request per `ROOM_USERS_MAX` people, one after another; the room as
// the last one left it.
export async function addRoomUsers(
  roomId: string,
  userNames: string[],
): Promise<RoomDetail> {
  const [first = [], ...rest] = inChunks(userNames, ROOM_USERS_MAX);
  let room = await jsonRequest<RoomDetail>(`/rooms/${roomId}/users`, "POST", {
    user_names: first,
  });
  for (const chunk of rest) {
    room = await jsonRequest<RoomDetail>(`/rooms/${roomId}/users`, "POST", {
      user_names: chunk,
    });
  }
  return room;
}

/** Delete the room. Its platform channel is kept unless `retireChannel`
 * asks for what `channel_on_delete` says; `channel` reports how that went. */
export async function deleteRoom(
  roomId: string,
  retireChannel: boolean,
): Promise<{ ok: boolean; channel: RetireOutcome | null }> {
  return jsonRequest(`/rooms/${roomId}?retire_channel=${retireChannel}`, "DELETE");
}

/** A room a bulk action left alone, and why, in the words the action on
 * that one room would be refused with. */
export interface BulkRoomRefusal {
  room_id: string;
  reason: string;
}

/** Archive or unarchive many rooms. The server skips, without failing, any
 * room the viewer may not change or that is gone, says how many it did
 * change, and names each it skipped with the reason. */
// One request per `BULK_ROOMS_MAX` rooms, one after another.
export async function bulkArchiveRooms(
  roomIds: string[],
  archived: boolean,
): Promise<{ updated: number; refused: BulkRoomRefusal[] }> {
  const done = { updated: 0, refused: [] as BulkRoomRefusal[] };
  for (const chunk of inChunks(roomIds, BULK_ROOMS_MAX)) {
    const result = await jsonRequest<{ updated: number; refused: BulkRoomRefusal[] }>(
      "/rooms/bulk-archive",
      "POST",
      { room_ids: chunk, archived },
    );
    done.updated += result.updated;
    done.refused.push(...result.refused);
  }
  return done;
}

// ── Room groups ──────────────────────────────────────────────────────────────

export interface RoomGroupDetail {
  id: string;
  name: string;
  description: string | null;
  color: string | null;
  parent_group_id: string | null;
  room_count: number;
  created_at: string;
}

export interface CreateRoomGroupInput {
  name: string;
  description?: string | null;
  color?: string | null;
  parent_group_id?: string | null;
}

// Only include `parent_group_id` when you intend to reparent: the backend keys
// off the field's presence (null = make top-level, absent = leave unchanged).
export interface UpdateRoomGroupInput {
  name?: string;
  description?: string | null;
  color?: string | null;
  parent_group_id?: string | null;
}

export async function fetchRoomGroups(): Promise<RoomGroupDetail[] | null> {
  return fetchJson<RoomGroupDetail[]>("/room-groups");
}

export async function createRoomGroup(
  input: CreateRoomGroupInput,
): Promise<RoomGroupDetail> {
  return jsonRequest<RoomGroupDetail>("/room-groups", "POST", input);
}

export async function updateRoomGroup(
  groupId: string,
  input: UpdateRoomGroupInput,
): Promise<RoomGroupDetail> {
  return jsonRequest<RoomGroupDetail>(`/room-groups/${groupId}`, "PATCH", input);
}

// One request per `BULK_ROOMS_MAX` rooms, one after another.
export async function assignRoomsToGroup(
  groupId: string,
  roomIds: string[],
): Promise<{ assigned: number }> {
  let assigned = 0;
  for (const chunk of inChunks(roomIds, BULK_ROOMS_MAX)) {
    const result = await jsonRequest<{ assigned: number }>(
      `/room-groups/${groupId}/rooms`,
      "PUT",
      { room_ids: chunk },
    );
    assigned += result.assigned;
  }
  return { assigned };
}

export async function deleteRoomGroup(groupId: string): Promise<void> {
  const res = await gatewayFetch(`${BASE}/room-groups/${groupId}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

export async function setRoomGroup(
  roomId: string,
  groupId: string | null,
): Promise<RoomDetail> {
  return jsonRequest<RoomDetail>(`/rooms/${roomId}/group`, "PUT", {
    group_id: groupId,
  });
}

// ── Agents ───────────────────────────────────────────────────────────────────

export interface KnownAgentType {
  key: string;
  connector_type: string;
  tool_count: number;
  options_schema: Record<string, unknown>;
}

export interface RegisterResult {
  id: string;
  api_key: string;
  oauth_client_id: string | null;
  oauth_client_secret: string | null;
}

export async function fetchAgents(): Promise<AgentSummary[] | null> {
  return fetchJson<AgentSummary[]>("/agents");
}

/** The agents the Agents list shows, throwing rather than answering null so
 * a failure can say why. */
/** Whether the server lets clients draw agents with icons from outside avatar services. */
export async function fetchAvatarSettings(): Promise<{ third_party_avatars_enabled: boolean }> {
  return jsonRequest<{ third_party_avatars_enabled: boolean }>("/agents/avatar-settings", "GET");
}

/** One page of the icons the server generates for an agent called `name`; page 0 leads with the one it gets unpicked. */
export async function fetchAgentIconChoices(name: string, page: number): Promise<string[]> {
  const query = new URLSearchParams({ name, page: String(page) });
  const { choices } = await jsonRequest<{ choices: string[] }>(`/agents/icon-choices?${query.toString()}`, "GET");
  return choices;
}

export async function loadAgents(): Promise<AgentListEntry[]> {
  return jsonRequest<AgentListEntry[]>("/agents", "GET");
}

/**
 * The agents the viewer may bring in, as the server's invite rule decides: into
 * `roomId`, less those already in it, or into a new room when it is absent.
 * `agent_ids` is null when the server cannot say (one from before the route),
 * where a picker offers every agent and leaves the refusal to the invite.
 */
export async function fetchRoomAgentCandidates(
  roomId?: string,
): Promise<{ agent_ids: string[] | null }> {
  const query = roomId ? `?room_id=${encodeURIComponent(roomId)}` : "";
  try {
    return await fetchJson<{ agent_ids: string[] }>(`/rooms/agent-candidates${query}`);
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return { agent_ids: null };
    throw err;
  }
}

/** Of `agents`, the ones a picker may offer given the candidates: all when unknown. */
export function invitableAgents<T extends { id: string }>(
  agents: readonly T[],
  candidateIds: readonly string[] | null | undefined,
): T[] {
  if (!candidateIds) return [...agents];
  const allowed = new Set(candidateIds);
  return agents.filter((agent) => allowed.has(agent.id));
}

export async function fetchAgent(agentId: string): Promise<AgentDetail | null> {
  return fetchJson<AgentDetail>(`/agents/${agentId}`);
}

export interface DeleteAgentResult {
  ok: boolean;
  // Chat platforms whose clean-up failed. The agent is deleted regardless;
  // each platform finishes the clean-up when its bridge next starts.
  bridge_cleanup_failures: string[];
}

/** Throws `ApiError` with the server's reason when it refuses. */
export async function deleteAgent(agentId: string): Promise<DeleteAgentResult> {
  return jsonRequest<DeleteAgentResult>(`/agents/${agentId}`, "DELETE");
}

export interface RenameAgentResult {
  agent: AgentSummary;
  old_name: string;
  // Chat platforms that could not be updated yet. The rename stands; each
  // catches up when its bridge next starts.
  bridge_failures: string[];
  templates_mentioning_old_name: string[];
}

// Renames the agent and sets its display name in one step. Pass the current
// display name to keep it, and null to clear it.
export async function renameAgent(
  agentId: string,
  name: string,
  displayName: string | null,
): Promise<RenameAgentResult> {
  return jsonRequest<RenameAgentResult>(`/agents/${agentId}/name`, "PUT", {
    name,
    display_name: displayName,
  });
}

export async function updateAgentAddressingPolicy(
  agentId: string,
  policy: AddressingPolicy | null,
): Promise<AgentDetail> {
  return jsonRequest<AgentDetail>(
    `/agents/${agentId}/addressing-policy`,
    "PUT",
    { policy },
  );
}

export async function updateAgentMidTurnDelivery(
  agentId: string,
  mode: "steer" | "queue",
): Promise<AgentDetail> {
  return jsonRequest<AgentDetail>(
    `/agents/${agentId}/mid-turn-delivery`,
    "PUT",
    { mid_turn_delivery: mode },
  );
}

export async function updateAgentCanManageAgents(
  agentId: string,
  enabled: boolean,
): Promise<AgentDetail> {
  return jsonRequest<AgentDetail>(
    `/agents/${agentId}/can-manage-agents`,
    "PUT",
    { enabled },
  );
}

export async function fetchKnownAgentTypes(): Promise<KnownAgentType[] | null> {
  return fetchJson<KnownAgentType[]>("/agents/known-types");
}

export async function registerKnownAgent(
  agentType: string,
  name: string,
  description: string,
  options: Record<string, unknown> = {},
): Promise<RegisterResult> {
  const res = await gatewayFetch(`${BASE}/agents/register`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ agent_type: agentType, name, description, options }),
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as RegisterResult;
}

export async function updateAgentOptions(
  agentId: string,
  options: Record<string, unknown>,
): Promise<AgentSummary> {
  const res = await gatewayFetch(`${BASE}/agents/${agentId}/options`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ options }),
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as AgentSummary;
}

export async function updateAgentDisplayName(
  agentId: string,
  displayName: string | null,
): Promise<AgentSummary> {
  return jsonRequest<AgentSummary>(
    `/agents/${agentId}/display-name`,
    "PUT",
    { display_name: displayName },
  );
}

export async function updateAgentDescription(
  agentId: string,
  description: string,
): Promise<AgentSummary> {
  return jsonRequest<AgentSummary>(
    `/agents/${agentId}/description`,
    "PUT",
    { description },
  );
}

export async function updateAgentIcon(
  agentId: string,
  iconUrl: string | null,
): Promise<AgentSummary> {
  return jsonRequest<AgentSummary>(
    `/agents/${agentId}/icon`,
    "PUT",
    { icon_url: iconUrl },
  );
}

export async function registerOtherAgent(
  name: string,
  description: string,
): Promise<RegisterResult> {
  const res = await gatewayFetch(`${BASE}/agents/register-other`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ name, description }),
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as RegisterResult;
}

// ── API Keys ─────────────────────────────────────────────────────────────────

export interface ApiKeyDetail {
  id: string;
  label: string;
  type: string;
  /** The start of the key's hash, not of the key: tells keys apart without
   *  giving any of the secret away. */
  key_prefix: string;
  created_at: string;
  /** `null` for a key that never expires. */
  expires_at: string | null;
  owner_id: string;
  owner_name: string;
  /** The agent that holds it, by its name now: its own key, or one retired
   *  while the agent stays. Null for any other key, and once the agent is
   *  gone. */
  agent_id: string | null;
  agent_name: string | null;
  // Copying the key, its owner's alone and never a retired one; and deleting
  // it, its owner's or an admin's for a key that adds agents or a retired one,
  // and never one an agent still holds, though one a deleted agent left
  // behind can go.
  can_reveal: boolean;
  can_delete: boolean;
}

/** A key that no longer authenticates, kept for a person to see and remove. */
export const RETIRED_KEY_TYPE = "retired";

export interface CreateApiKeyResult {
  id: string;
  label: string;
  key: string;
  created_at: string;
  expires_at: string | null;
}

/** Days until a new key stops working, or `"never"`. The server allows 1–365. */
export type ApiKeyLifetime = number | "never";

/** The caller's own keys. */
export async function loadApiKeys(): Promise<ApiKeyDetail[]> {
  return jsonRequest<ApiKeyDetail[]>("/api-keys", "GET");
}

/** Every key in the workspace, for its admins. */
export async function loadWorkspaceApiKeys(): Promise<ApiKeyDetail[]> {
  return jsonRequest<ApiKeyDetail[]>("/api-keys/workspace", "GET");
}

export async function createApiKey(
  label: string,
  expiresInDays: ApiKeyLifetime,
): Promise<CreateApiKeyResult> {
  const res = await gatewayFetch(`${BASE}/api-keys`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ label, expires_in_days: expiresInDays }),
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as CreateApiKeyResult;
}

export async function revealApiKey(keyId: string): Promise<string> {
  const res = await gatewayFetch(`${BASE}/api-keys/${keyId}/reveal`, {
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
  const data = (await res.json()) as { key: string };
  return data.key;
}

export async function deleteApiKey(keyId: string): Promise<void> {
  await jsonRequest<{ ok: boolean }>(`/api-keys/${encodeURIComponent(keyId)}`, "DELETE");
}

// ── Guardrails ───────────────────────────────────────────────────────────────

/** The Switch Trust policy that checks the workspace's messages, its
 *  organization's: null `policy_id` when nothing checks them, `policy_name`
 *  when Switch Trust gave none, and null `policy_url` when the policy is on a
 *  Switch Trust Switch can't link into. */
export interface WorkspaceGuardrails {
  checking: boolean;
  policy_id: string | null;
  policy_name: string | null;
  policy_url: string | null;
}

export async function loadWorkspaceGuardrails(): Promise<WorkspaceGuardrails> {
  return jsonRequest<WorkspaceGuardrails>("/workspace/guardrails", "GET");
}

// ── Collaborations ───────────────────────────────────────────────────────────

export interface BridgeConfigSchema {
  type: string;
  properties: Record<
    string,
    {
      type?: string;
      title?: string;
      description?: string;
      default?: unknown;
      format?: string;
    }
  >;
  required?: string[];
}

export interface BridgeTypeInfo {
  key: string;
  // How a person names the platform ("Microsoft Teams").
  display_name: string;
  // The platform's logo as SVG markup, or null where Switch ships none. Drawn
  // as an image from a data: URL, never inlined into the page.
  icon_svg: string | null;
  config_schema: BridgeConfigSchema;
  // Whether this platform can create channels at all. Fixed per platform.
  channel_creation_supported: boolean;
  // The platform's page under the messaging-apps docs, or null where there is none.
  docs_slug: string | null;
  // Whether its people can be searched, which linking an account needs.
  directory_search_supported: boolean;
  // Whether its connections receive the platform's events on an address of their own.
  receives_webhooks: boolean;
  // For a platform that receives webhooks, whether Switch has a public address
  // for it to send them to; null for one that receives none. Absent on an
  // older server.
  public_address?: boolean | null;
}

export async function fetchBridges(): Promise<BridgeDetail[] | null> {
  return fetchJson<BridgeDetail[]>("/collaborations");
}

export async function fetchBridgeTypes(): Promise<BridgeTypeInfo[] | null> {
  return fetchJson<BridgeTypeInfo[]>("/collaborations/types");
}

export async function createBridge(
  bridgeType: string,
  displayName: string,
  connectionConfig: Record<string, unknown>,
  // Posting true for a platform that doesn't support channel creation returns 400.
  channelCreationEnabled: boolean,
  // Makes it the app new rooms use when none is named.
  setAsDefault: boolean,
): Promise<BridgeDetail> {
  const res = await gatewayFetch(`${BASE}/collaborations`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({
      bridge_type: bridgeType,
      display_name: displayName,
      connection_config: connectionConfig,
      channel_creation_enabled: channelCreationEnabled,
      set_as_default: setAsDefault,
    }),
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as BridgeDetail;
}

/** Slack's create-app page, filled in with the app Switch needs, and its manifest for pasting by hand. */
export async function fetchSlackOwnAppSetup(): Promise<{
  create_url: string;
  manifest?: Record<string, unknown>;
}> {
  return jsonRequest("/collaborations/setup/slack", "GET");
}

/** A check the server makes with the platform itself, which can take several of the platform's calls, each with a time
 * limit of its own on the server. It waits as long as a long request does, so a platform that does not answer gets the
 * server's sentence rather than a timeout here. */
async function ownAppCheck<T>(path: string, body: Record<string, string>): Promise<T> {
  const res = await gatewayFetch(
    `${BASE}${path}`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as T;
}

/** Whether a Slack app's two tokens work, and its workspace. A refusal says which token is wrong. */
export async function checkSlackTokens(
  botToken: string,
  appToken: string,
): Promise<{ workspace_id: string; workspace_name: string; bot_name: string }> {
  return ownAppCheck("/collaborations/setup/slack/check", {
    bot_token: botToken,
    app_token: appToken,
  });
}

/** A Zulip organization as its server describes itself, and whether Switch works with it. A refusal says why in plain words. */
export async function checkZulipServer(serverUrl: string): Promise<ZulipServerInfo> {
  return zulipServerInfoFromJson(
    await ownAppCheck<unknown>("/collaborations/setup/zulip/server", zulipServerBody(serverUrl)),
  );
}

/** Whether a person's Zulip account can make the Switch bot, the person's name and the turn mode. A refusal says
 * what is wrong with the account. */
export async function checkZulipAccount(account: ZulipAccountToCheck): Promise<ZulipAccountChecked> {
  return zulipAccountCheckedFromJson(
    await ownAppCheck<unknown>("/collaborations/setup/zulip/account", zulipAccountBody(account)),
  );
}

/** Whether a Zulip bot's email and key work, its owner and the turn mode, and likewise the agent bots owner where
 * one is given. A refusal says what is wrong with the bot or the account. */
export async function checkZulipBot(bot: ZulipBot): Promise<ZulipBotChecked> {
  return zulipBotCheckedFromJson(
    await ownAppCheck<unknown>("/collaborations/setup/zulip/check", zulipBotBody(bot)),
  );
}

export async function fetchBridgeUsers(
  bridgeId: string,
): Promise<ExternalUserSummary[] | null> {
  return fetchJson<ExternalUserSummary[]>(
    `/collaborations/${bridgeId}/users`,
  );
}

// Union of external (bridged human) users across every bridge. Used by the
// addressing-policy editor, whose `users` dimension keys off ExternalUser ids.
export async function fetchAllExternalUsers(): Promise<
  ExternalUserSummary[] | null
> {
  const bridges = await fetchBridges();
  if (bridges === null) return null;
  const perBridge = await Promise.all(
    bridges.map((b) => fetchBridgeUsers(b.bridge_id)),
  );
  const byId = new Map<string, ExternalUserSummary>();
  for (const users of perBridge) {
    for (const u of users ?? []) byId.set(u.id, u);
  }
  return [...byId.values()];
}

// Throws rather than returning false: a connection created by installing the
// Switch app is refused here with a 409 saying to disconnect the app instead,
// and a caller that only sees "it didn't work" would leave the operator
// clicking Delete at a row that will never go.
export async function deleteBridge(bridgeId: string): Promise<{ ok: boolean }> {
  return jsonRequest<{ ok: boolean }>(`/collaborations/${bridgeId}`, "DELETE");
}

// Stops and starts the app in every server process. What it learned about its
// platform at start is learned again: a Slack workspace that has since allowed
// user groups gets one per agent.
export async function restartBridge(bridgeId: string): Promise<BridgeDetail> {
  return jsonRequest<BridgeDetail>(`/collaborations/${bridgeId}/restart`, "POST");
}

export interface BridgeUpdateInput {
  agent_greetings_enabled?: boolean;
  channel_creation_enabled?: boolean;
  // Merged over the stored config, not substituted for it. Used to set the
  // distributed Teams app's default team — see `updateBridge`'s callers in
  // the Teams placements panel.
  connection_config?: Record<string, unknown>;
}

// Throws with the server's reason, so a refused switch says why rather than
// flicking back as if nothing had been asked.
export async function updateBridge(
  bridgeId: string,
  update: BridgeUpdateInput,
): Promise<BridgeDetail> {
  return jsonRequest<BridgeDetail>(`/collaborations/${bridgeId}`, "PATCH", update);
}

/** Put new tokens on a connection to the workspace's own app, after the old ones were rotated or leaked. Switch checks
 * them with the platform before saving and restarts the connection with them, waiting as long as the check at setup
 * does; a token it won't take is refused with a sentence of its own. The body carries the tokens: do not log it. */
export async function replaceBridgeTokens(bridgeId: string, tokens: Record<string, string>): Promise<BridgeDetail> {
  const res = await gatewayFetch(
    `${BASE}/collaborations/${bridgeId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ connection_config: tokens }),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as BridgeDetail;
}

/** Name the account that makes a Zulip connection's agent bots, or with null turn agent bots off. Switch signs in to
 * Zulip as that account before saving, and refuses one it won't take with a sentence of its own; it waits as long as
 * the same check at setup does. The body carries the key: do not log it. */
export async function setZulipAgentBotsOwner(bridgeId: string, owner: ZulipAccount | null): Promise<BridgeDetail> {
  const res = await gatewayFetch(
    `${BASE}/collaborations/${bridgeId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(zulipAgentBotsBody(owner)),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as BridgeDetail;
}

// ── Your chat accounts ───────────────────────────────────────────────────────
//
// Which account in each messaging app is the signed-in person. A link waits
// until the account itself confirms it, by posting a one-time code from it,
// and counts for nothing before then. Every call here throws `ApiError` with
// the server's words: they say what to do next (the app is not running, the
// account is a bot nobody can link, the code has already been used).

/** An account linked to the signed-in person, from `GET /auth/me/identities`. */
export interface LinkedIdentity {
  /** The account's row id, which the calls below take. */
  id: string;
  bridge_id: string;
  bridge_display_name: string;
  bridge_type: string;
  external_user_id: string;
  external_username: string;
  /** How to name the account: absent (older servers) or `has_handle` true
   *  means `@external_username`; else the person's name, as the platform
   *  shows it, because the handle is one Switch made up. */
  external_display_name?: string;
  has_handle?: boolean;
  /** False for a link made before links had to be confirmed: it counts, and
   *  its owner is asked to confirm it. */
  verified: boolean;
  /** When the link started counting. */
  linked_at: string;
  /** For an older link: whether a request to confirm it is waiting for the
   *  account. It ending while the link stays means the confirmation was
   *  cancelled (a wrong number tapped, say), not the link. */
  awaiting_confirmation: boolean;
}

/** An account waiting to confirm a link to the signed-in person. It counts
 *  for nothing yet. */
export interface PendingIdentity {
  id: string;
  bridge_id: string;
  bridge_display_name: string;
  bridge_type: string;
  external_user_id: string;
  external_username: string;
  /** How to name the account: absent (older servers) or `has_handle` true
   *  means `@external_username`; else the person's name, as the platform
   *  shows it, because the handle is one Switch made up. */
  external_display_name?: string;
  has_handle?: boolean;
  /** Who started it, when that was an admin rather than the person. */
  requested_by_name: string | null;
  /** When the last code stops working; null when none has been issued. */
  code_expires_at: string | null;
}

/** A one-time code that confirms a link when posted from the account. The
 *  server keeps no copy: asking again issues a new one and retires this. */
export interface LinkCode {
  code: string;
  expires_at: string;
  /** Its lifetime when issued, to count down on this machine's clock rather
   *  than compare `expires_at` with a clock that may be wrong. */
  expires_in_seconds: number;
  /** How to post it on this platform, in Markdown whose only markup is the
   *  command in backticks. */
  instructions: string;
  /** The message Switch sent the account with numbers to tap, the quicker way
   *  to confirm; absent from a server that sends none. */
  prompt?: LinkPrompt | null;
}

/** The direct message offering numbers to tap: tapping `number` confirms
 *  the link, the same proof as posting the code. */
export interface LinkPrompt {
  number: number;
  sent: boolean;
  /** Why no message went out, when `sent` is false. */
  unavailable_reason: string | null;
  /** Opens the message on the platform, where it can link to one. */
  link: string | null;
}

export interface IdentityClaimant {
  user_id: string;
  user_name: string;
  verified: boolean;
  can_unlink: boolean;
}

/** The account a claim was made on, with everyone recognised on it and, when
 *  the link now waits for the account, the code that confirms it. */
export interface ClaimedAccount extends ExternalUserSummary {
  claimed_by: IdentityClaimant[];
  link_request: { user_id: string; code: LinkCode | null } | null;
}

export interface DirectoryPerson {
  /** The platform's own id for the account, which a claim names. */
  external_user_id: string;
  username: string;
  display_name: string;
  email: string | null;
  /** False when `username` is a handle Switch made up for someone the
   *  platform gave none (Telegram without a username): show the name alone. */
  has_handle: boolean;
  /** The account's row id when Switch has seen it, else null. */
  known_external_user_id: string | null;
  claimed_by: IdentityClaimant[];
}

/** Who a search found. `known` means the platform has no directory and the
 *  answer is only the accounts Switch has seen, which `note` explains. */
export interface DirectorySearch {
  source: "directory" | "known";
  note: string | null;
  users: DirectoryPerson[];
}

/** A link made before links had to be confirmed, as an admin reviews them. */
export interface UnconfirmedLink {
  id: string;
  external_user_id: string;
  external_username: string;
  user_id: string;
  user_name: string;
}

export async function fetchMyIdentities(): Promise<LinkedIdentity[]> {
  return jsonRequest<LinkedIdentity[]>("/auth/me/identities", "GET");
}

export async function fetchMyPendingIdentities(): Promise<PendingIdentity[]> {
  return jsonRequest<PendingIdentity[]>("/auth/me/identities/pending", "GET");
}

export async function searchBridgeDirectory(
  bridgeId: string,
  query: string,
): Promise<DirectorySearch> {
  return jsonRequest<DirectorySearch>(
    `/collaborations/${bridgeId}/directory?query=${encodeURIComponent(query)}`,
    "GET",
  );
}

/** Start linking an account to the signed-in person. */
export async function claimBridgeIdentity(
  bridgeId: string,
  person: { external_user_id: string; username: string },
): Promise<ClaimedAccount> {
  return jsonRequest<ClaimedAccount>(`/collaborations/${bridgeId}/identities`, "POST", {
    external_user_id: person.external_user_id,
    username: person.username,
    expects_confirmation: true,
    // Asks Switch to message the account a number to tap as well; a server
    // that sends none ignores it and the code is the way.
    wants_prompt: true,
  });
}

/** A fresh code for the signed-in person's link to this account, and a new
 *  message to tap, replacing any issued before. */
export async function issueLinkCode(bridgeId: string, identityId: string): Promise<LinkCode> {
  return jsonRequest<LinkCode>(
    `/collaborations/${bridgeId}/identities/${identityId}/code`,
    "POST",
    { wants_prompt: true },
  );
}

/** Stop waiting for the account to confirm. Never unlinks: an older link
 *  being confirmed keeps counting. */
export async function cancelLinkRequest(bridgeId: string, identityId: string): Promise<void> {
  await jsonRequest<ClaimedAccount>(
    `/collaborations/${bridgeId}/identities/${identityId}/request`,
    "DELETE",
  );
}

/** Unlink the signed-in person from this account, and drop any link to it
 *  still waiting. Anyone else linked to it stays linked. */
export async function releaseBridgeIdentity(bridgeId: string, identityId: string): Promise<void> {
  await jsonRequest<ClaimedAccount>(
    `/collaborations/${bridgeId}/identities/${identityId}`,
    "DELETE",
  );
}

export async function fetchUnconfirmedLinks(bridgeId: string): Promise<UnconfirmedLink[]> {
  return jsonRequest<UnconfirmedLink[]>(
    `/collaborations/${bridgeId}/identities/unconfirmed`,
    "GET",
  );
}

/** Stop trusting these older links until each owner confirms theirs. Returns
 *  how many stopped counting. */
export async function requireLinkConfirmation(
  bridgeId: string,
  links: readonly UnconfirmedLink[],
): Promise<number> {
  const result = await jsonRequest<{ moved: number }>(
    `/collaborations/${bridgeId}/identities/require-confirmation`,
    "POST",
    { links: links.map((link) => ({ id: link.id, user_id: link.user_id })) },
  );
  return result.moved;
}

/** Make a team the connection's default for new channels, which also turns
 *  channel creation on. Throws `ApiError` with the server's reason — the team
 *  is not one Switch is in, the connection is restarting, Microsoft could not
 *  be asked — rather than returning null, so the dialog can say which. */
export async function setDefaultTeamsTeam(
  bridgeId: string,
  teamId: string,
): Promise<BridgeDetail> {
  return jsonRequest<BridgeDetail>(`/collaborations/${bridgeId}`, "PATCH", {
    connection_config: { team_id: teamId },
    channel_creation_enabled: true,
  });
}

// ── Teams placements ─────────────────────────────────────────────────────────
//
// Which of the organisation's teams the distributed Teams app is in. Chosen
// from the connection once a Microsoft admin has approved the app — see
// `BridgeDetail.team_placement_supported`. Every call here is refused (404)
// for a bridge that is not a running connection on that app.

export interface TeamPlacement {
  team_id: string;
  name: string;
  /** Null when the team's apps could not be read (archived, restricted). */
  has_switch: boolean | null;
  is_default: boolean;
}

export interface TeamPlacements {
  teams: TeamPlacement[];
  default_team_id: string | null;
  // Whether the app is in the organisation's catalogue yet, which adding it
  // to a team needs. `catalog_problem` says why when it is not, and the
  // package can be downloaded for a Teams admin to upload by hand.
  in_catalog: boolean;
  catalog_problem: string | null;
}

// Throws, carrying the server's own words: a 404 means this connection is not
// on the distributed app, 503 that it is not running right now, and 502 that
// Microsoft refused the call — all of them are read by the panel rather than
// collapsed into a boolean.
export async function fetchTeamPlacements(bridgeId: string): Promise<TeamPlacements> {
  return jsonRequest<TeamPlacements>(`/collaborations/${bridgeId}/teams`, "GET");
}

export async function addBridgeToTeam(bridgeId: string, teamId: string): Promise<void> {
  return noContentRequest(
    `/collaborations/${bridgeId}/teams/${encodeURIComponent(teamId)}`,
    "POST",
  );
}

export async function removeBridgeFromTeam(
  bridgeId: string,
  teamId: string,
): Promise<void> {
  return noContentRequest(
    `/collaborations/${bridgeId}/teams/${encodeURIComponent(teamId)}`,
    "DELETE",
  );
}

export interface DownloadedFile {
  blob: Blob;
  filename: string;
}

// The app package for a Teams admin to upload by hand, when the app is not in
// the organisation's catalogue yet. Fetched (rather than a plain link) so the
// panel can keep the admin on the page and report a failure in place, the
// same way `exportRoomYaml` does for a text download.
export async function fetchTeamsAppPackage(bridgeId: string): Promise<DownloadedFile> {
  const res = await gatewayFetch(`${BASE}/collaborations/${bridgeId}/teams-package`, {
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
  const match = res.headers.get("Content-Disposition")?.match(/filename="?([^"]+)"?/);
  return { blob: await res.blob(), filename: match?.[1] ?? "switch-teams-app.zip" };
}

// ── Installed apps ───────────────────────────────────────────────────────────
//
// The other way a connection comes into being: instead of an operator
// registering their own app and pasting its credentials, they install this
// deployment's app into their workspace and the platform hands the credential
// back. Most deployments have no app of their own, so `fetchInstallablePlatforms`
// answering with an empty list is the ordinary case and not a failure.

export interface InstalledApp {
  id: string;
  platform: string;
  external_workspace_id: string;
  // What a person calls it — a chat's room, or the workspace an OAuth install
  // came from — while it still has one. Null once it has ended, and for a chat
  // whose room the viewer may not see; absent from a server that predates it.
  name?: string | null;
  // "active", "disconnected" (ended here) or "revoked" (ended at the
  // platform). The last two are kept apart because an operator whose
  // connection stopped working needs to know which of the two it was.
  status: string;
  // The platform's own spelling of what was granted, shown verbatim.
  scopes: string;
  bridge_id: string | null;
  installed_at: string;
  ended_at: string | null;
  can_disconnect: boolean;
}

// A platform installed by claiming a chat (Telegram) rather than by OAuth, and
// what the signed-in person may do with it. Worked out by the server because
// the split — an admin connects the first chat, members the rest — depends on
// whether the organisation has a connection yet. `connected` outlives the
// chats: the connection stays until an admin deletes it.
export interface ClaimablePlatform {
  platform: string;
  connected: boolean;
  can_add_chat: boolean;
}

// The OAuth platforms, offered to a tenant admin only, as the list they have
// always been read as — with the claim-based platforms carried alongside, from
// the same response, rather than fetched a second time.
export type InstallablePlatforms = string[] & {
  claimable?: ClaimablePlatform[];
};

export async function fetchInstallablePlatforms(): Promise<InstallablePlatforms> {
  const res = await fetchJson<{
    platforms: string[];
    claimable?: ClaimablePlatform[];
  }>("/messaging-apps");
  return Object.assign([...res.platforms], { claimable: res.claimable ?? [] });
}

export async function fetchInstalledApps(): Promise<InstalledApp[]> {
  const res = await fetchJson<{ installs: InstalledApp[] }>(
    "/messaging-apps/installs",
  );
  return res.installs;
}

// Answers with a URL rather than redirecting, because the install has to begin
// in a top-level window on the platform's own domain — a redirect returned to
// this fetch would be followed by the fetch.
export async function beginAppInstall(platform: string): Promise<string> {
  const res = await jsonRequest<{ authorize_url: string }>(
    `/messaging-apps/${platform}/install`,
    "POST",
  );
  return res.authorize_url;
}

// A link that adds the bot to a group and connects it, and the bare code a
// channel admin posts as `/connect <code>` instead, after adding the bot by
// `bot_handle`. The link and code work once, for ten minutes.
export interface ChatClaim {
  url: string;
  code: string;
  bot_handle: string;
}

export async function beginChatClaim(platform: string): Promise<ChatClaim> {
  return jsonRequest<ChatClaim>(`/messaging-apps/${platform}/claim`, "POST");
}

// Throwing, because 502 here means the platform refused to revoke, nothing was
// destroyed, and trying again is the right next move — all of which is in the
// message and none of which survives a boolean.
export async function disconnectApp(installId: string): Promise<InstalledApp> {
  return jsonRequest<InstalledApp>(
    `/messaging-apps/installs/${installId}`,
    "DELETE",
  );
}

// ── Auth ────────────────────────────────────────────────────────────────────

export interface UserInfo {
  id: string;
  name: string;
  email: string;
  role: string;
  created_at: string;
}

export async function login(email: string, password: string): Promise<UserInfo> {
  return jsonRequest<UserInfo>("/auth/login", "POST", { email, password });
}

/** What signing out answers. `endSessionUrl` is set when the session stood on
 * a WorkOS AuthKit session: the browser goes there for WorkOS to end that too,
 * and comes back to sign-in. `notice` says what could not be ended. */
export interface SignedOut {
  endSessionUrl: string | null;
  notice: string | null;
}

interface SignOutAnswer {
  end_session_url?: string | null;
  detail?: unknown;
}

function signedOut(answer: SignOutAnswer, notice: string | null): SignedOut {
  return { endSessionUrl: answer.end_session_url ?? null, notice };
}

/** Creates an account and signs it in, where the server offers sign-up. */
export async function signUp(input: {
  email: string;
  password: string;
  display_name: string | null;
}): Promise<UserInfo> {
  const referral = signUpReferral();
  const res = await gatewayFetch(`${BASE}/auth/signup`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      // A header, not a body field: the body is strict, and an older server
      // ignores a header it does not know.
      ...(referral === null ? {} : { "X-Switch-Referral": referral }),
    },
    body: JSON.stringify(input),
  });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as UserInfo;
}

// Throws when the cookie wasn't cleared, so a failed sign-out never looks
// like a signed-out browser that a reload would sign straight back in.
export async function logout(): Promise<SignedOut> {
  return signedOut(await jsonRequest<SignOutAnswer>("/auth/logout", "POST"), null);
}

/** The signed-in account, as Your account shows it. */
export interface Me extends UserInfo {
  // False for an account made through single sign-on, which has no password
  // of its own to change.
  has_password: boolean;
}

export async function fetchMe(): Promise<Me> {
  return jsonRequest<Me>("/auth/me", "GET");
}

export async function fetchTeamSurvey(): Promise<TeamSurvey> {
  return jsonRequest<TeamSurvey>("/auth/me/team-survey", "GET");
}

export async function answerTeamSurvey(answers: TeamSurveyAnswers): Promise<TeamSurvey> {
  return jsonRequest<TeamSurvey>("/auth/me/team-survey", "PUT", answers);
}

/** A message for Switch support, from the Contact support dialog (Switch
 * Cloud only). `page` is where it was sent from, for context. */
export interface SupportRequestInput {
  subject: string;
  message: string;
  page?: string;
}

export interface SupportRequestSent {
  /** The address it went to. */
  sent_to: string;
}

/** E-mails Switch support, replying to the signed-in person. The server
 * limits how many each person and workspace may send (429, with when to try
 * again), and answers 503 when it cannot send e-mail at all. */
export async function sendSupportRequest(
  input: SupportRequestInput,
): Promise<SupportRequestSent> {
  return jsonRequest<SupportRequestSent>("/support/requests", "POST", input);
}

export async function fetchLicense(): Promise<LicenseText> {
  return fetchJson<LicenseText>("/license");
}

export async function fetchLicenseAcceptance(): Promise<LicenseAcceptance> {
  return jsonRequest<LicenseAcceptance>("/auth/me/license", "GET");
}

export async function acceptLicense(version: string): Promise<LicenseAcceptance> {
  return jsonRequest<LicenseAcceptance>("/auth/me/license", "PUT", { version });
}

/** Records on the server that the Free Beta notice has been shown to the
 * caller, so neither the dashboard nor Switch Console shows it again by
 * itself. Asking again changes nothing. */
export async function markFreeBetaSeen(): Promise<{ free_beta_seen: boolean }> {
  return jsonRequest<{ free_beta_seen: boolean }>("/auth/me/free-beta-seen", "PUT");
}

export async function changeMyName(name: string): Promise<Me> {
  return jsonRequest<Me>("/auth/me", "PATCH", { name });
}

/** What deleting the account (or, with `reset`, resetting the test
 * account) would be refused with now, saying what to do first, or null when
 * it would go ahead. A reset tears down the cloud machine itself, so that
 * blocks only a deletion. */
/** What deleting (or resetting) the account would do now: the refusal it
 * would answer, or null; the Switch Cloud it removes with it (`box`, a v1
 * `cloud_machine`, or null for none); and whether a copy kept from before a
 * move to a box still exists, which goes too. */
export type CloudKind = "box" | "cloud_machine" | null;

export interface AccountDeletionCheck {
  refusal: string | null;
  /** The Switch Cloud the deletion removes with the account. */
  cloud: CloudKind;
  /** How many go: a box in each workspace the person uses. */
  cloudCount: number;
  movedRecently: boolean;
  /** The organizations only this person is in, which can go with the account. */
  organizations: OwnOrganization[];
  /** What deleting with those organizations would be refused with; `refusal` keeps them. */
  refusalWithOrganizations: string | null;
}

export interface OwnOrganization {
  id: string;
  name: string;
  workspaces: string[];
}

export async function accountDeletionCheck(mode: "delete" | "reset"): Promise<AccountDeletionCheck> {
  const path = mode === "reset" ? "/auth/me/deletion?mode=reset" : "/auth/me/deletion";
  const check = await jsonRequest<{
    refusal: string | null;
    machine?: string | null;
    machines?: number;
    moved_recently?: boolean;
    organizations?: OwnOrganization[];
    refusal_with_organizations?: string | null;
  }>(path, "GET");
  return {
    refusal: check.refusal,
    cloud: check.machine === "box" || check.machine === "cloud_machine" ? check.machine : null,
    cloudCount: typeof check.machines === "number" ? check.machines : 0,
    movedRecently: check.moved_recently === true,
    organizations: Array.isArray(check.organizations) ? check.organizations : [],
    refusalWithOrganizations: check.refusal_with_organizations ?? null,
  };
}

/** Deletes the account everywhere, confirmed by its email typed out. While
 * the account's Switch Cloud is still being removed it answers `finished:
 * false` with what it waits on, having deleted nothing yet: asking again
 * carries on, and the account goes only once its cloud machine has. */
export async function deleteMyAccount(
  email: string,
  deleteOrganizations: boolean,
): Promise<StartOverProgress> {
  const res = await gatewayFetch(
    `${BASE}/auth/me?progress=1`,
    {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, delete_organizations: deleteOrganizations }),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return startOverProgress((await res.json().catch(() => ({}))) as StartOverAnswer);
}

/** Where wiping a test account (or what it owns, keeping its login) has got
 * to: `finished` once it is done and the browser signed out; otherwise
 * `waiting` says what it waits on, and asking again carries on.
 * `endSessionUrl`, once finished, is where the browser goes for WorkOS to end
 * the AuthKit session it stood on, as signing out does. */
export interface StartOverProgress {
  finished: boolean;
  waiting: string | null;
  endSessionUrl: string | null;
}

interface StartOverAnswer {
  finished?: boolean;
  waiting?: unknown;
  end_session_url?: string | null;
}

function startOverProgress(body: StartOverAnswer): StartOverProgress {
  if (body.finished === false) {
    return {
      finished: false,
      waiting: typeof body.waiting === "string" ? body.waiting : null,
      endSessionUrl: null,
    };
  }
  return { finished: true, waiting: null, endSessionUrl: body.end_session_url ?? null };
}

/** Wipes a test account and everything it owns, on a test server that allows it, confirmed by its email.
 * While a cloud machine is still being torn down it says what it waits on; a server older than that
 * answer finished whenever it answered. */
export async function resetTestAccount(email: string): Promise<StartOverProgress> {
  const res = await gatewayFetch(
    `${BASE}/auth/me/reset-test-account`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return startOverProgress((await res.json().catch(() => ({}))) as StartOverAnswer);
}

export async function startOverTestAccount(email: string): Promise<StartOverProgress> {
  const res = await gatewayFetch(
    `${BASE}/auth/me/start-over`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return startOverProgress((await res.json()) as StartOverAnswer);
}

/** A sign-in link Switch Console handed this browser, as its page asks about
 * it before spending it. */
export interface BrowserHandoffPeek {
  // Whose link it is, and the workspace it opens; null when it names none, or
  // one deleted since.
  name: string;
  email: string;
  workspace_name: string | null;
  // Whom this browser is signed in as already, if anyone.
  signed_in_as: { name: string; email: string } | null;
  same_person: boolean;
}

// The code goes in the body, never in an address, so no log or Referer holds it.
export async function peekBrowserHandoff(code: string): Promise<BrowserHandoffPeek> {
  return jsonRequest<BrowserHandoffPeek>("/auth/handoff/peek", "POST", { code });
}

/** Spends the link and signs this browser in; `next` is the page to open. */
export async function redeemBrowserHandoff(code: string): Promise<{ next: string }> {
  return jsonRequest<{ next: string }>("/auth/handoff/redeem", "POST", { code });
}

export type SignupMode = "default_tenant" | "invite_only" | "open";

/** One of the sign-in buttons configured for the identity provider: `id`
 * goes back to `/auth/oidc/login` to start that way of signing in. */
export interface OidcLoginOption {
  id: string;
  label: string;
}

export interface AuthConfig {
  password_login_enabled: boolean;
  /** Whether this page offers sign-up; absent from older servers. */
  web_signup_enabled?: boolean;
  /** Whether this server allows self-service account deletion; absent from older servers. */
  account_deletion_enabled?: boolean;
  /** Whether this is a test server, which offers test tools; absent from older servers. */
  test_account_reset_enabled?: boolean;
  oidc_enabled: boolean;
  oidc_provider_label: string | null;
  /** One sign-in button each (Google, GitHub…); empty for one labelled
   * `oidc_provider_label`. Absent from older servers. */
  oidc_login_options?: OidcLoginOption[];
  /** Whether `/auth/oidc/login?screen_hint=sign-up` opens the identity
   * provider on its sign-up screen (WorkOS AuthKit); absent from older servers. */
  oidc_sign_up_screen?: boolean;
  signup_mode: SignupMode;
  /** Whether this server reports usage, so the dashboard sends it none when
   * it does not; absent from older servers, which take none. */
  telemetry_enabled?: boolean;
  /** Which kind of server this is; absent from older servers. */
  deployment_kind?: "switch_cloud" | "managed_by_console" | "self_hosted";
}

// ── Session and workspaces ──────────────────────────────────────────────────

export type TenantRole = "admin" | "member";

export type OrganizationRole = "org_admin" | "member";

export interface TenantMembership {
  id: string;
  slug: string;
  name: string;
  role: TenantRole;
  organization_role: OrganizationRole | null;
  organization_id: string | null;
  /** When it was archived; null while it is not. Only its organization's
   * admins, and the operator, are ever told of an archived one: nobody else
   * may enter it. */
  archived_at: string | null;
}

export interface SessionUser {
  id: string;
  name: string;
  email: string;
  is_operator: boolean;
}

export type SessionStateName = "ready" | "needs_selection" | "needs_workspace";

export interface Session {
  user: SessionUser;
  tenant: TenantMembership | null;
  tenants: TenantMembership[];
  state: SessionStateName;
  // Whether the caller may create a new organization with its first workspace.
  can_create_workspace: boolean;
  // Whether the caller may add a workspace to the current organization.
  can_add_workspace: boolean;
  // Whether an invitation naming an e-mail is sent there by this server.
  invite_email_enabled: boolean;
  // Whether the caller may set up the deployment's connector apps: the
  // operator, and the admins of its only organization while it has one.
  can_manage_connector_apps: boolean;
  // Whether those apps are set up here in the dashboard, by the admins of
  // the deployment's organization, which has exactly one; with several, the
  // operator sets them up with the switch-connector-apps command. Absent
  // from a server from before it said.
  connector_apps_in_dashboard?: boolean;
  // Whether a new organization is created in the account every Switch
  // product shares, with one workspace, under its naming rules. Absent from a
  // server from before it said.
  organizations_in_directory?: boolean;
  // Switch Trust's web app, which the product switcher opens. Absent from a
  // server from before it said.
  trust_url?: string;
  // Where the Contact support dialog sends messages (Switch Cloud only); its
  // fallback names it. Absent elsewhere, and from a server from before it said.
  support_email?: string | null;
  // Whether the caller's organizations in that account couldn't be read just
  // now, so creating one isn't offered until they can. Absent from a server
  // from before it said.
  organizations_unreadable?: boolean;
  // Whether the caller, in no workspace yet, is already in an organization in
  // that account that Switch doesn't follow yet. Absent from a server from
  // before it said.
  in_unfollowed_organization?: boolean;
  // Whether the Free Beta notice was already shown to the caller, by the
  // dashboard or Switch Console, so neither opens it by itself again. Absent
  // from a server from before it said.
  free_beta_seen?: boolean;
}

/** The signed-in session, or null when nobody is signed in. Any other
 * failure throws: a server error is not the same answer as "signed out". */
export async function fetchSession(): Promise<Session | null> {
  try {
    return await jsonRequest<Session>("/auth/session", "GET");
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return null;
    throw err;
  }
}

/** Create an organization with a first workspace of the same name, and switch
 * the session into the workspace. */
export async function createTenant(name: string): Promise<TenantMembership> {
  // Creating it in the account every Switch product shares can take the
  // server up to 90 seconds, past the usual request timeout: giving up sooner
  // shows a failure for an organization that is still being made, and trying
  // again finds it made.
  const res = await gatewayFetch(
    `${BASE}/organizations`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  const created = (await res.json()) as { workspace: TenantMembership };
  return created.workspace;
}

export interface OrganizationSummary {
  id: string;
  slug: string;
  name: string;
  role: OrganizationRole;
}

/** The organizations of the workspaces the caller may enter. */
export async function fetchOrganizations(): Promise<OrganizationSummary[]> {
  return jsonRequest<OrganizationSummary[]>("/organizations", "GET");
}

export interface WorkspaceCounts {
  id: string;
  users: number;
  agents: number;
}

/** How many people and agents each workspace the caller may enter has. */
export async function fetchWorkspaceCounts(): Promise<WorkspaceCounts[]> {
  return jsonRequest<WorkspaceCounts[]>("/tenants/counts", "GET");
}

export async function switchTenant(tenantId: string): Promise<void> {
  await jsonRequest(`/tenants/${encodeURIComponent(tenantId)}/switch`, "POST");
}

export interface Member {
  user_id: string;
  name: string;
  email: string;
  role: TenantRole;
  created_at: string;
  // The account agents added with the shared registration token are owned
  // by: not a person.
  service_account: boolean;
  organization_role: OrganizationRole | null;
  // An organization admin with no membership of their own here, listed
  // because the organization makes them an admin of every workspace.
  via_organization: boolean;
  // What you may do with this member, as the server decides it: change their
  // role or remove them (an admin, your own row included, never an
  // organization admin's), and hand them something you own. The reasons are
  // set when you administer the workspace but the flag is still false: the
  // last admin, or making the service account an admin.
  can_change_role: boolean;
  change_role_blocked_reason: string | null;
  can_remove: boolean;
  remove_blocked_reason: string | null;
  can_receive_transfer: boolean;
}

export async function fetchMembers(tenantId: string): Promise<Member[]> {
  return jsonRequest<Member[]>(`/tenants/${encodeURIComponent(tenantId)}/members`, "GET");
}

// Owner only, and only once the workspace is empty: the server refuses
// otherwise, listing what is left.
export async function deleteWorkspace(tenantId: string, name: string): Promise<void> {
  await jsonRequest(`/tenants/${encodeURIComponent(tenantId)}`, "DELETE", { name });
}

/** The longest name the server takes for a workspace. */
export const WORKSPACE_NAME_MAX = 255;

/** Rename the bound workspace. The server trims the name and answers with
 * it as stored. */
export async function renameWorkspace(
  tenantId: string,
  name: string,
): Promise<{ id: string; name: string }> {
  return jsonRequest(`/tenants/${encodeURIComponent(tenantId)}`, "PATCH", { name });
}

export type OwnershipKind =
  | "agent"
  | "room"
  | "package"
  | "reference"
  | "reference_type"
  | "document"
  | "template";

export interface OwnershipTransferResult {
  kind: OwnershipKind;
  id: string;
  owner_id: string;
  // An agent's API key is re-issued to its new owner, who has to reconnect it.
  agent_key_reissued: boolean;
}

// The current owner or the platform operator, to a current member of the workspace.
export async function transferOwnership(
  kind: OwnershipKind,
  id: string,
  newOwnerId: string,
): Promise<OwnershipTransferResult> {
  return jsonRequest<OwnershipTransferResult>("/ownership/transfer", "POST", {
    kind,
    id,
    new_owner_id: newOwnerId,
  });
}

export async function updateMemberRole(
  tenantId: string,
  userId: string,
  role: TenantRole,
): Promise<Member> {
  return jsonRequest<Member>(
    `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}`,
    "PATCH",
    { role },
  );
}

/** Who receives what a removed member owns in the workspace: the admin
 * removing them when that admin is a member, otherwise its longest-standing
 * other admin. */
export interface RemovalHeir {
  user_id: string;
  name: string;
  email: string;
}

export interface MemberRemovalPreview {
  /** Null when the workspace has no other admin: what they own stays theirs. */
  handed_over_to: RemovalHeir | null;
}

export interface MemberRemovalResult {
  ok: true;
  /** Sign-ins Switch could not revoke at a vendor. */
  warning: string | null;
  handed_over_to: RemovalHeir | null;
  /** How many of each kind passed to `handed_over_to`; kinds with none are absent. */
  handed_over: Partial<Record<Exclude<OwnershipKind, "agent">, number>>;
}

export async function previewMemberRemoval(
  tenantId: string,
  userId: string,
): Promise<MemberRemovalPreview> {
  return jsonRequest<MemberRemovalPreview>(
    `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}/removal`,
    "GET",
  );
}

export async function removeMember(
  tenantId: string,
  userId: string,
): Promise<MemberRemovalResult> {
  return jsonRequest<MemberRemovalResult>(
    `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}`,
    "DELETE",
  );
}

export interface OrganizationMember {
  user_id: string;
  name: string;
  email: string;
  role: OrganizationRole;
  created_at: string;
  /** After a demotion: sign-ins Switch could not revoke at a vendor while
   * taking away what they held in workspaces they were in only as an
   * organization admin. */
  warning: string | null;
  // The account agents added with the shared registration token are owned
  // by: not a person, and never made an admin.
  service_account: boolean;
  /** What you may do with them, as the server decides it: making them Org
   * Admin not where the members come from account settings Switch cannot
   * change; removing them as an Org Admin only; neither for the
   * organization's only Org Admin, which the `_blocked_reason` says. */
  can_change_role: boolean;
  change_role_blocked_reason: string | null;
  can_grant_org_admin: boolean;
  can_remove: boolean;
  remove_blocked_reason: string | null;
}

export interface OrganizationAuditEvent {
  id: string;
  occurred_at: string;
  actor_user_id: string | null;
  // Read from the account, so a removed member or the platform operator is
  // named too; null only once the account is gone.
  actor_name: string | null;
  action: string;
  target_type: string;
  target_id: string | null;
  target_name: string | null;
  details: Record<string, unknown> | null;
}

export interface CurrentOrganization {
  id: string;
  slug: string;
  name: string;
  // Null for the platform operator there through operator access alone.
  role: OrganizationRole | null;
  // Its members, and who is its Org Admin, come from a directory kept outside
  // Switch: people are added and made Org Admin there, not here.
  members_from_directory: boolean;
  // Changes made here to those members are made in that directory too, so
  // they last; the admin may first be sent to sign in there.
  directory_takes_changes: boolean;
  // Whether the caller is one of its admins, and whether they may manage its
  // members and read what needs their attention: its admins, or the
  // operator while it has none.
  administers: boolean;
  can_manage_members: boolean;
}

export async function fetchCurrentOrganization(): Promise<CurrentOrganization> {
  return jsonRequest<CurrentOrganization>("/organizations/current", "GET");
}

/** The Switch Trust policy the organization connected, as its admins see
 * it: never the API key, only its last four characters. */
export interface OrganizationGuardrails {
  connected: boolean;
  policy_id: string | null;
  /** Switch Trust's name for the policy, from its answer when connected. */
  policy_name: string | null;
  /** Where Switch Trust shows the policy; null when Switch can't link there. */
  policy_url: string | null;
  api_key_last4: string | null;
  connected_by_name: string | null;
  connected_at: string | null;
  /** Whether the agent inventory sent to Switch Trust carries managed
   * agents' instructions; false when not connected. */
  share_agent_instructions: boolean;
}

export async function fetchOrganizationGuardrails(): Promise<OrganizationGuardrails> {
  return jsonRequest("/organizations/current/guardrails", "GET");
}

/** Connect a policy, checked with Switch Trust first; refused when it
 * refuses the policy ID or the key. */
export async function connectOrganizationGuardrails(
  policyId: string,
  apiKey: string,
): Promise<OrganizationGuardrails> {
  return jsonRequest("/organizations/current/guardrails", "PUT", {
    policy_id: policyId,
    api_key: apiKey,
  });
}

/** Turn sharing managed agents' instructions with Switch Trust's agent
 * inventory on or off; refused while no policy is connected. */
export async function setOrganizationGuardrailsSharing(
  shareAgentInstructions: boolean,
): Promise<OrganizationGuardrails> {
  return jsonRequest("/organizations/current/guardrails", "PATCH", {
    share_agent_instructions: shareAgentInstructions,
  });
}

export async function disconnectOrganizationGuardrails(): Promise<OrganizationGuardrails> {
  return jsonRequest("/organizations/current/guardrails", "DELETE");
}

/** The longest organization name the server takes. */
export const ORGANIZATION_NAME_MAX = 255;

/** Rename the organization; its admins only. */
export async function renameOrganization(name: string): Promise<{ id: string; name: string }> {
  return jsonRequest("/organizations/current", "PATCH", { name });
}

/** One of the organization's workspaces, as its Workspaces page lists it.
 * The counts are what each list shows: people (org admins included),
 * agents, and rooms not archived. `admins` names its admins by membership,
 * the organization's admins left out. */
export interface OrganizationWorkspace extends TenantMembership {
  created_at: string;
  users: number;
  agents: number;
  rooms: number;
  admins: string[];
  can_archive: boolean;
  archive_blocked_reason: string | null;
  can_restore: boolean;
}

export async function fetchOrganizationWorkspaces(): Promise<OrganizationWorkspace[]> {
  return jsonRequest<OrganizationWorkspace[]>("/organizations/current/workspaces", "GET");
}

function organizationWorkspacePath(workspaceId: string, rest = ""): string {
  return `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}${rest}`;
}

/** Rename one of the organization's workspaces, from the organization. */
export async function renameOrganizationWorkspace(
  workspaceId: string,
  name: string,
): Promise<{ id: string; name: string }> {
  return jsonRequest(organizationWorkspacePath(workspaceId), "PATCH", { name });
}

/** Make exactly `userIds` the workspace's admins among its members who are
 * not organization admins; the rest become members. All or nothing. */
export async function setOrganizationWorkspaceAdmins(
  workspaceId: string,
  userIds: string[],
): Promise<{ id: string; name: string; admins: string[] }> {
  return jsonRequest(organizationWorkspacePath(workspaceId, "/admins"), "PUT", {
    user_ids: userIds,
  });
}

export interface WorkspaceArchiveState {
  id: string;
  name: string;
  archived_at: string | null;
}

export async function archiveOrganizationWorkspace(
  workspaceId: string,
): Promise<WorkspaceArchiveState> {
  return jsonRequest(organizationWorkspacePath(workspaceId, "/archive"), "POST");
}

export async function restoreOrganizationWorkspace(
  workspaceId: string,
): Promise<WorkspaceArchiveState> {
  return jsonRequest(organizationWorkspacePath(workspaceId, "/restore"), "POST");
}

/** One of the organization's workspaces someone holds a membership in. */
export interface OrganizationMemberWorkspace {
  id: string;
  name: string;
  role: TenantRole;
  archived: boolean;
  // Why they can't be removed from it, whoever asks: set only for the
  // agent-registration service account in the default workspace.
  remove_blocked_reason: string | null;
}

/** Add someone already in the organization to one of its workspaces. */
export async function addToOrganizationWorkspace(
  workspaceId: string,
  userId: string,
  role: TenantRole,
): Promise<OrganizationMemberWorkspace> {
  return jsonRequest(organizationWorkspacePath(workspaceId, "/members"), "POST", {
    user_id: userId,
    role,
  });
}

export async function changeOrganizationWorkspaceRole(
  workspaceId: string,
  userId: string,
  role: TenantRole,
): Promise<OrganizationMemberWorkspace> {
  return jsonRequest(
    organizationWorkspacePath(workspaceId, `/members/${encodeURIComponent(userId)}`),
    "PATCH",
    { role },
  );
}

export async function previewOrganizationWorkspaceRemoval(
  workspaceId: string,
  userId: string,
): Promise<MemberRemovalPreview> {
  return jsonRequest(
    organizationWorkspacePath(workspaceId, `/members/${encodeURIComponent(userId)}/removal`),
    "GET",
  );
}

/** With `deleteOwned`, the agents, devices and cloud box the person owns
 * there are deleted first; without, a person who owns agents there is
 * refused with what they own (`ownedRefusal`). */
export async function removeFromOrganizationWorkspace(
  workspaceId: string,
  userId: string,
  deleteOwned: boolean,
): Promise<MemberRemovalResult & { deleted: DeletedBelongings | null }> {
  return jsonRequest(
    organizationWorkspacePath(
      workspaceId,
      `/members/${encodeURIComponent(userId)}${deleteOwned ? "?delete_owned=true" : ""}`,
    ),
    "DELETE",
  );
}

/** What someone owns in an organization's workspaces, as a removal refused
 * for their agents lists it. Deleted by a removal asked to: `agents` (by
 * name), `machines` (devices they connected) and `cloud_boxes`. Removed by any
 * removal: `service_connections`. Handed to another admin by any removal:
 * `handed_over`, by kind. */
export interface OwnedBelongings {
  agents: string[];
  machines: number;
  cloud_boxes: number;
  service_connections: number;
  handed_over: MemberRemovalResult["handed_over"];
  /** Rooms they started as chats, which stay with the people in them. */
  rooms_kept: number;
}

/** How many of each a removal asked to delete what the person owns deleted. */
export interface DeletedBelongings {
  agents: number;
  machines: number;
  cloud_boxes: number;
}

/** What the person owns, when `err` is a removal refused because they own
 * agents; null for any other failure. */
export function ownedRefusal(err: unknown): OwnedBelongings | null {
  if (!(err instanceof ApiError) || err.status !== 409) return null;
  const detail = err.detail;
  if (detail === null || typeof detail !== "object") return null;
  const record = detail as Record<string, unknown>;
  if (record.error !== "owns_agents" || record.owned === null || typeof record.owned !== "object") {
    return null;
  }
  return record.owned as OwnedBelongings;
}

/** An invite link to one of the organization's workspaces. */
export async function inviteToOrganizationWorkspace(
  workspaceId: string,
  input: CreateInvitationInput,
): Promise<CreatedInvitation> {
  return jsonRequest(organizationWorkspacePath(workspaceId, "/invitations"), "POST", input);
}

/** Add a workspace to the current organization. The session stays where it is. */
export async function createOrganizationWorkspace(name: string): Promise<TenantMembership> {
  return jsonRequest<TenantMembership>("/organizations/current/workspaces", "POST", { name });
}

/** What an organization set for a service across its workspaces: on or off,
 * and whether workspace admins may change it. */
export interface OrganizationServiceSetting {
  enabled: boolean;
  locked: boolean;
}

/** A catalog service as its organization's admins see it. */
export interface OrganizationService {
  slug: string;
  name: string;
  category: string;
  description: string;
  /** Null: the organization has no say, and each workspace decides. */
  setting: OrganizationServiceSetting | null;
  updated_by_name: string | null;
  updated_at: string | null;
  /** Why the server switched it off everywhere, whatever any workspace says; null if it didn't. */
  server_switched_off: string | null;
  /** In how many of the organization's workspaces it is on now. */
  workspaces_on: number;
  /** Workspaces whose admin set it themselves: an unlocked setting doesn't reach them. */
  workspaces_set_own: number;
  /** People across the organization's workspaces with it connected, each once. */
  connected_members: number;
  /** The connector whose app it signs in through, which the organization
   * sets up for it (Google Workspace's, for Google Docs); absent from older
   * servers. */
  app_slug?: string;
  /** The connectors that replace it, each set on its own; absent from older servers. */
  replaced_by?: string[];
}

export interface OrganizationServices {
  /** How many workspaces the organization has. */
  workspaces: number;
  services: OrganizationService[];
}

export async function fetchOrganizationServices(): Promise<OrganizationServices> {
  return jsonRequest<OrganizationServices>("/organizations/current/services", "GET");
}

/** Set a service for every workspace; `warning` says what could not be revoked yet. */
export async function setOrganizationService(
  service: string,
  setting: OrganizationServiceSetting,
): Promise<{ warning: string | null }> {
  return jsonRequest(`/organizations/current/services/${service}`, "PUT", setting);
}

/** Give up the organization's say in a service. */
export async function clearOrganizationService(
  service: string,
): Promise<{ warning: string | null }> {
  return jsonRequest(`/organizations/current/services/${service}`, "DELETE");
}

/** An organization member as its Users page lists them: with the
 * organization's workspaces they hold a membership in. An org admin in none
 * is in the organization as a whole. */
export interface OrganizationMemberEntry extends OrganizationMember {
  workspaces: OrganizationMemberWorkspace[];
}

export async function fetchOrganizationMembers(): Promise<OrganizationMemberEntry[]> {
  return jsonRequest<OrganizationMemberEntry[]>("/organizations/current/members", "GET");
}

export async function updateOrganizationRole(
  userId: string,
  role: OrganizationRole,
): Promise<OrganizationMember> {
  return jsonRequest<OrganizationMember>(
    `/organizations/current/members/${encodeURIComponent(userId)}`,
    "PATCH",
    { role },
  );
}

/** The warning names sign-ins that could not be revoked at a vendor, if any.
 * With `deleteOwned`, the agents, devices and cloud boxes the person owns in
 * the organization's workspaces are deleted first; without, a person who owns
 * agents there is refused with what they own (`ownedRefusal`). */
export async function removeOrganizationMember(
  userId: string,
  deleteOwned: boolean,
): Promise<{ warning: string | null; deleted: DeletedBelongings | null }> {
  return jsonRequest<{ warning: string | null; deleted: DeletedBelongings | null }>(
    `/organizations/current/members/${encodeURIComponent(userId)}${deleteOwned ? "?delete_owned=true" : ""}`,
    "DELETE",
  );
}

/** An invitation to an organization whose members come from its account
 * settings (WorkOS), as they have it: the email is sent there, and accepting
 * it signs the person in to the organization. `state` is theirs: pending,
 * accepted, revoked or expired. */
export interface OrganizationInvitation {
  id: string;
  email: string;
  role: OrganizationRole;
  state: string;
  created_at: string;
  expires_at: string;
  /** The link the email carries, while the invitation is pending, for the
   * admin to send themselves when the email is slow or lands in spam. Absent
   * where the account settings give none. */
  accept_url?: string | null;
}

export async function fetchOrganizationInvitations(): Promise<OrganizationInvitation[]> {
  return jsonRequest<OrganizationInvitation[]>("/organizations/current/invitations", "GET");
}

export async function inviteToOrganization(
  email: string,
  role: OrganizationRole,
): Promise<OrganizationInvitation> {
  return jsonRequest<OrganizationInvitation>("/organizations/current/invitations", "POST", {
    email,
    role,
  });
}

export async function resendOrganizationInvitation(id: string): Promise<void> {
  await noContentRequest(
    `/organizations/current/invitations/${encodeURIComponent(id)}/resend`,
    "POST",
  );
}

export async function revokeOrganizationInvitation(id: string): Promise<void> {
  await noContentRequest(`/organizations/current/invitations/${encodeURIComponent(id)}`, "DELETE");
}

/** A link that adds whoever opens it to an organization whose members come
 * from its account settings (WorkOS), as a Member: several people, until it
 * expires, runs out of uses or is revoked. `allowed_domains`, when set, are
 * the email domains it is good for. Never its token, which is shown once. */
export interface OrganizationInviteLink {
  id: string;
  uses_remaining: number;
  allowed_domains: string[] | null;
  created_by: string;
  created_by_name: string | null;
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
}

export interface CreatedOrganizationInviteLink extends OrganizationInviteLink {
  token: string;
}

export interface OrganizationInviteLinkInput {
  expires_in_hours: number;
  uses_remaining: number;
  allowed_domains: string[] | null;
}

export async function fetchOrganizationInviteLinks(): Promise<OrganizationInviteLink[]> {
  return jsonRequest<OrganizationInviteLink[]>("/organizations/current/invitation-links", "GET");
}

export async function createOrganizationInviteLink(
  input: OrganizationInviteLinkInput,
): Promise<CreatedOrganizationInviteLink> {
  return jsonRequest<CreatedOrganizationInviteLink>(
    "/organizations/current/invitation-links",
    "POST",
    input,
  );
}

export async function revokeOrganizationInviteLink(id: string): Promise<void> {
  await noContentRequest(
    `/organizations/current/invitation-links/${encodeURIComponent(id)}`,
    "DELETE",
  );
}

// Mirrors `OrganizationIssueKind` in core/switch_core/db/audit.py, by hand.
export type OrganizationIssueKind =
  | "no_org_admin"
  | "workspace_without_admin"
  | "agents_without_acting_owner"
  | "directory_organization_deleted";

/** Something in the organization that needs an admin's attention now. Read
 * from how things stand, so it is gone once fixed. */
export interface OrganizationIssue {
  kind: OrganizationIssueKind;
  // Null for an issue of the organization's own.
  workspace_id: string | null;
  workspace_name: string | null;
  agents: string[];
}

/** Its admins only, and the platform operator while it has none. */
export async function fetchOrganizationIssues(): Promise<OrganizationIssue[]> {
  return jsonRequest<OrganizationIssue[]>("/organizations/current/issues", "GET");
}

export const ORGANIZATION_AUDIT_PAGE = 50;

/** One page of the organization's audit log, newest first: the most recent
 * events, or those before `before` (an `occurred_at` from an earlier page). */
export async function fetchOrganizationAuditEvents(
  before: string | null,
): Promise<OrganizationAuditEvent[]> {
  const query = new URLSearchParams({ limit: String(ORGANIZATION_AUDIT_PAGE) });
  if (before !== null) query.set("before", before);
  return jsonRequest<OrganizationAuditEvent[]>(
    `/organizations/current/audit-events?${query}`,
    "GET",
  );
}

/** An organization you're still a member of, though in none of its
 * workspaces: someone removed from their last one is left in it. */
export interface OrganizationWithoutWorkspace {
  id: string;
  name: string;
}

export async function fetchOrganizationsWithoutWorkspace(): Promise<
  OrganizationWithoutWorkspace[]
> {
  return jsonRequest<OrganizationWithoutWorkspace[]>("/organizations/without-workspace", "GET");
}

/** Who receives what the person owns in a workspace they leave with the
 * organization. */
export interface LeaveHeir {
  id: string;
  name: string;
  email: string;
}

/** One of the organization's workspaces the person leaves with it, and who
 * receives what they own there; null when nobody would. */
export interface LeaveWorkspace {
  id: string;
  name: string;
  handed_over_to: LeaveHeir | null;
}

/** What leaving the organization would do now, as the server works it out,
 * so every client shows the same facts. `linked`: its members come from
 * WorkOS, so leaving also leaves it in Switch Trust. `refusal`: what leaving
 * would be refused with now, or null. */
export interface LeavePreview {
  organization: { id: string; name: string };
  linked: boolean;
  workspaces: LeaveWorkspace[];
  belongings: OwnedBelongings;
  refusal: string | null;
}

/** 404 when the caller is not a member. */
export async function fetchLeavePreview(organizationId: string): Promise<LeavePreview> {
  return jsonRequest<LeavePreview>(
    `/organizations/${encodeURIComponent(organizationId)}/leave`,
    "GET",
  );
}

/** What leaving did: `warning` names sign-ins Switch couldn't revoke at a
 * vendor, `deleted` counts what `deleteOwned` deleted. */
export interface LeaveResult {
  ok: true;
  warning: string | null;
  deleted: DeletedBelongings | null;
}

/** Leave the organization; the answer moves the session to another
 * organization's workspace, or to none. With `deleteOwned`, the agents,
 * devices and cloud boxes the caller owns in its workspaces are deleted
 * first; without, a caller who owns agents there is refused with what they
 * own (`ownedRefusal`). */
export async function leaveOrganization(
  organizationId: string,
  deleteOwned: boolean,
): Promise<LeaveResult> {
  return jsonRequest<LeaveResult>(
    `/organizations/${encodeURIComponent(organizationId)}/leave?delete_owned=${deleteOwned}`,
    "POST",
  );
}

export interface Invitation {
  id: string;
  role: TenantRole;
  email: string | null;
  expires_at: string;
  uses_remaining: number;
  revoked_at: string | null;
  created_by: string;
  created_at: string;
}

export type EmailDelivery = "sent" | "not_configured" | "failed" | "not_requested";

export interface CreatedInvitation extends Invitation {
  // The plaintext token, returned once, at creation, and never again.
  token: string;
  email_delivery: EmailDelivery;
}

export interface CreateInvitationInput {
  role: TenantRole;
  email: string | null;
  expires_in_hours: number;
  uses_remaining: number;
}

// ── Data retention ─────────────────────────────────────────────────────────

export const MAX_MESSAGE_RETENTION_DAYS = 3650;

export interface RetentionPolicy {
  // Null means messages are kept forever.
  message_retention_days: number | null;
  updated_at: string | null;
  updated_by_user_id: string | null;
}

export interface RetentionPreview {
  message_retention_days: number;
  messages_to_delete: number;
}

export async function fetchRetentionPolicy(tenantId: string): Promise<RetentionPolicy> {
  return jsonRequest<RetentionPolicy>(
    `/tenants/${encodeURIComponent(tenantId)}/retention`,
    "GET",
  );
}

export async function previewRetentionPolicy(
  tenantId: string,
  days: number,
): Promise<RetentionPreview> {
  return jsonRequest<RetentionPreview>(
    `/tenants/${encodeURIComponent(tenantId)}/retention/preview?days=${days}`,
    "GET",
  );
}

export async function setRetentionPolicy(
  tenantId: string,
  days: number,
): Promise<RetentionPolicy> {
  return jsonRequest<RetentionPolicy>(
    `/tenants/${encodeURIComponent(tenantId)}/retention`,
    "PUT",
    { message_retention_days: days },
  );
}

export async function clearRetentionPolicy(tenantId: string): Promise<RetentionPolicy> {
  return jsonRequest<RetentionPolicy>(
    `/tenants/${encodeURIComponent(tenantId)}/retention`,
    "DELETE",
  );
}

// ── Public rooms on private channels ──────────────────────────────────────

/** Why a listed room starts unticked. */
export type PrivateChannelRoomCaution =
  | "members_not_listed"
  | "channel_type_not_recorded"
  | "channel_type_unknown"
  | "many_people"
  | "bridge_not_connected";

export interface PrivateChannelRoom {
  room_id: string;
  name: string;
  bridge_id: string;
  bridge_name: string | null;
  bridge_type: string | null;
  // The recorded type; null when none was recorded.
  channel_type: string | null;
  people: number;
  // Null when the room's messaging app is not running.
  members_listed: boolean | null;
  cautions: PrivateChannelRoomCaution[];
  recommended: boolean;
}

export interface MakeRoomsPrivateResult {
  changed: string[];
  skipped: { room_id: string; reason: string }[];
}

export interface AskPlatformResult {
  answered: { room_id: string; channel_type: string }[];
  unanswered: { room_id: string; reason: "bridge_not_connected" | "could_not_tell" }[];
  // Set when the batch stopped early.
  stopped: "rate_limited" | "timed_out" | null;
  // Listed rooms still to ask about: no recorded type, not already found
  // unplaceable.
  remaining: number;
}

/** The most rooms one apply changes; the server refuses more. */
export const MAKE_PRIVATE_MAX = 200;

/** How many rooms the review page would list. One query; no platform. */
export async function countPrivateChannelRooms(tenantId: string): Promise<number> {
  const result = await jsonRequest<{ count: number }>(
    `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/count`,
    "GET",
  );
  return result.count;
}

/** Ask the messaging apps about a batch of rooms of unrecorded type; the
 * answers are saved on the rooms. */
export async function askPlatformAboutRooms(tenantId: string): Promise<AskPlatformResult> {
  return jsonRequest<AskPlatformResult>(
    `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/ask-platform`,
    "POST",
    {},
  );
}

/** The Public rooms bound to a private channel, a group, a DM or a channel
 * of unrecorded type. A dry run: changes nothing, calls no platform. */
export async function previewPrivateChannelRooms(
  tenantId: string,
): Promise<PrivateChannelRoom[]> {
  const result = await jsonRequest<{ rooms: PrivateChannelRoom[] }>(
    `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms`,
    "GET",
  );
  return result.rooms;
}

// One request per `MAKE_PRIVATE_MAX` rooms, one after another.
export async function makeRoomsPrivate(
  tenantId: string,
  roomIds: string[],
): Promise<MakeRoomsPrivateResult> {
  const done: MakeRoomsPrivateResult = { changed: [], skipped: [] };
  for (const chunk of inChunks(roomIds, MAKE_PRIVATE_MAX)) {
    const result = await jsonRequest<MakeRoomsPrivateResult>(
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/make-private`,
      "POST",
      { room_ids: chunk },
    );
    done.changed.push(...result.changed);
    done.skipped.push(...result.skipped);
  }
  return done;
}

// ── Erasing a person ───────────────────────────────────────────────────────

export interface PersonClaimant {
  user_id: string;
  name: string;
}

/** `identity`: someone on a connected app, `id` is their platform identity.
 * `former`: someone on an app since disconnected, `id` is the sender id their
 * messages carry, and `bridge_name` is null. `member`: someone taking part
 * from Switch Console, `id` is their member client, `platform` is `switch` and
 * `bridge_name` is null; a deleted account's is named "Former member". */
export interface Person {
  id: string;
  kind: "identity" | "former" | "member";
  username: string;
  platform: string;
  bridge_name: string | null;
  message_count: number;
  claimed_by: PersonClaimant[];
}

export type ErasureState = "queued" | "running" | "done" | "failed";

export interface Erasure {
  id: string;
  state: ErasureState;
  identities: number;
  identities_erased: number;
  messages_deleted: number;
  files_deleted: number;
  error: string | null;
  requested_by_user_id: string | null;
  created_at: string;
  completed_at: string | null;
}

export async function fetchPeople(tenantId: string): Promise<Person[]> {
  return jsonRequest<Person[]>(`/tenants/${encodeURIComponent(tenantId)}/people`, "GET");
}

export async function fetchErasures(tenantId: string): Promise<Erasure[]> {
  return jsonRequest<Erasure[]>(`/tenants/${encodeURIComponent(tenantId)}/erasures`, "GET");
}

export async function erasePeople(tenantId: string, people: Person[]): Promise<Erasure> {
  return jsonRequest<Erasure>(`/tenants/${encodeURIComponent(tenantId)}/erasures`, "POST", {
    external_user_ids: people.filter((p) => p.kind === "identity").map((p) => p.id),
    former_sender_ids: people.filter((p) => p.kind === "former").map((p) => p.id),
    member_client_ids: people.filter((p) => p.kind === "member").map((p) => p.id),
  });
}

export async function fetchInvitations(tenantId: string): Promise<Invitation[]> {
  return jsonRequest<Invitation[]>(
    `/tenants/${encodeURIComponent(tenantId)}/invitations`,
    "GET",
  );
}

export async function createInvitation(
  tenantId: string,
  input: CreateInvitationInput,
): Promise<CreatedInvitation> {
  return jsonRequest<CreatedInvitation>(
    `/tenants/${encodeURIComponent(tenantId)}/invitations`,
    "POST",
    input,
  );
}

export async function revokeInvitation(
  tenantId: string,
  invitationId: string,
): Promise<void> {
  await jsonRequest(
    `/tenants/${encodeURIComponent(tenantId)}/invitations/${encodeURIComponent(invitationId)}`,
    "DELETE",
  );
}

/** `already_member`: they were in the workspace already at the invitation's
 * role or above, so nothing changed and the invitation wasn't spent. */
export interface InvitationAcceptResult extends TenantMembership {
  already_member: boolean;
}

export async function acceptInvitation(token: string): Promise<InvitationAcceptResult> {
  return jsonRequest<InvitationAcceptResult>("/invitations/accept", "POST", { token });
}

/** A live invitation addressed to the signed-in person's own email, to a
 * workspace they are not in yet (or at a higher role). Never the token. */
export interface AddressedInvitation {
  id: string;
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  role: TenantRole;
  expires_at: string;
  invited_by: string;
  created_at: string;
}

export async function fetchMyInvitations(): Promise<AddressedInvitation[]> {
  return fetchJson<AddressedInvitation[]>("/invitations/mine");
}

/** Accepts it by id, their email standing in for the token, and switches the
 * session into its workspace. */
export async function acceptMyInvitation(
  invitation: AddressedInvitation,
): Promise<InvitationAcceptResult> {
  return jsonRequest<InvitationAcceptResult>("/invitations/mine/accept", "POST", {
    tenant_id: invitation.tenant_id,
    invitation_id: invitation.id,
  });
}

/** What an invitation is to, and nothing else. */
export interface InvitationPreview {
  workspace_name: string;
  organization_name: string | null;
  role: TenantRole;
  /** An organization invite link: they join the organization, and the
   * workspace is only where they land in it. */
  joins_organization: boolean;
}

/** Refused exactly as accepting it now would be; changes nothing. */
export async function previewInvitation(token: string): Promise<InvitationPreview> {
  return jsonRequest<InvitationPreview>("/invitations/preview", "POST", { token });
}

/** Whether the server refused because the account hasn't confirmed its email
 * address, which accepting an invitation sent to it and joining a workspace
 * by its domain need. */
export function emailUnverified(err: unknown): boolean {
  if (!(err instanceof ApiError) || !err.detail || typeof err.detail !== "object") return false;
  return (err.detail as Record<string, unknown>).error === "email_unverified";
}

/** `sent`: a link was mailed now. `already_sent`: one went out moments ago,
 * so none was. Either way another may be asked for in `retry_after_seconds`. */
export interface EmailConfirmationRequested {
  status: "sent" | "already_sent";
  email: string;
  retry_after_seconds: number;
}

/** Mails the signed-in account a link confirming its address. A limit on
 * links refuses with 429 whose `error` is `daily_limit`,
 * `too_many_unanswered` or `server_limit`, and whose message says what to do. */
export async function requestEmailConfirmation(): Promise<EmailConfirmationRequested> {
  return jsonRequest<EmailConfirmationRequested>("/auth/email/confirmation", "POST");
}

/** "We sent a link to X; you can send another in N minutes", for a link that
 * went out moments ago. */
export function alreadySentText(requested: EmailConfirmationRequested): string {
  const minutes = Math.max(1, Math.ceil(requested.retry_after_seconds / 60));
  return `We sent a link to ${requested.email}; you can send another in ${minutes} minute${minutes === 1 ? "" : "s"}.`;
}

/** `already_confirmed`: the address was confirmed before this link. */
export interface EmailConfirmed {
  email: string;
  already_confirmed: boolean;
}

/** Confirms the signed-in account's address with the link mailed to it. */
export async function confirmEmail(token: string): Promise<EmailConfirmed> {
  return jsonRequest<EmailConfirmed>("/auth/email/confirm", "POST", { token });
}

// Unauthenticated: tells the login page which methods to offer.
export async function fetchAuthConfig(): Promise<AuthConfig> {
  const config = await jsonRequest<AuthConfig>("/auth/config", "GET");
  // Usage reporting needs the same answer, and need not ask for it again.
  learnTelemetryEnabled(config.telemetry_enabled ?? false);
  return config;
}

// Full-page navigation (not fetch): the IdP redirect round-trip must happen
// at the top level so cookies and the callback redirect work. `provider` is
// one of the configured login options, or null for the provider's own choice;
// `next` is where on the dashboard to land. `screenHint` opens WorkOS AuthKit
// on its sign-in or sign-up screen; generic OIDC ignores it.
export function oidcLoginUrl(
  provider: string | null,
  next: string | null,
  options?: { screenHint?: "sign-in" | "sign-up" },
): string {
  const query = new URLSearchParams();
  if (provider !== null) query.set("provider", provider);
  if (next !== null) query.set("next", next);
  if (options?.screenHint !== undefined) query.set("screen_hint", options.screenHint);
  // Where the link that brought this tab came from, for a sign-in that makes an account.
  const referral = signUpReferral();
  if (referral !== null) query.set("referral", referral);
  const search = query.toString();
  return `${BASE}/auth/oidc/login${search === "" ? "" : `?${search}`}`;
}

/** Where an admin signs in again when a change to their organization's
 * members needs it, and comes back to `next` (the server lands anywhere off
 * the dashboard on its home instead). With the WorkOS organization the server
 * named, the sign-in is to it, so its own way of signing in applies. */
export function organizationSignInUrl(next: string, organizationId: string | null): string {
  const query = new URLSearchParams({ next });
  if (organizationId !== null) query.set("organization_id", organizationId);
  return `${BASE}/auth/oidc/login?${query.toString()}`;
}

/** The server's answer when a change to a linked organization's members
 * waits on the admin signing in again. */
export function needsOrganizationSignIn(err: unknown): boolean {
  if (!(err instanceof ApiError) || !err.detail || typeof err.detail !== "object") return false;
  return (err.detail as Record<string, unknown>).error === "directory_sign_in_required";
}

/** The WorkOS organization a sign-in asked for by `needsOrganizationSignIn`
 * is to, when the server named one. */
export function organizationToSignInTo(err: unknown): string | null {
  if (!needsOrganizationSignIn(err)) return null;
  const named = (err as ApiError & { detail: Record<string, unknown> }).detail.organization_id;
  return typeof named === "string" ? named : null;
}

/** Whether the change that asked for a sign-in had already taken away the
 * person's workspace access before it did. */
export function signInAfterAccessEnded(err: unknown): boolean {
  return (
    needsOrganizationSignIn(err) &&
    (err as ApiError & { detail: Record<string, unknown> }).detail.access_ended === true
  );
}

export async function changePassword(
  currentPassword: string,
  newPassword: string,
): Promise<void> {
  await jsonRequest("/auth/me/password", "PUT", {
    current_password: currentPassword,
    new_password: newPassword,
  });
}

// ── Resources (References & Documents) ─────────────────────────────────────

export interface ReferenceTypeInfo {
  type: string;
  display_name: string;
  instructions: string;
  value_schema: Record<string, unknown>;
  value_hint: string;
  is_builtin: boolean;
  // Null for a built-in. A user-defined type names its author wherever it is
  // offered: its instructions are prose every agent in the room is told to follow.
  owner_id: string | null;
  owner_name: string | null;
}

export interface ReferenceTypeDetail {
  type: string;
  display_name: string;
  instructions: string;
  value_schema: Record<string, unknown>;
  value_hint: string;
  is_builtin: boolean;
  owner_id: string;
  owner_name: string | null;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  shadowed_by_builtin: boolean;
  created_at: string;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
}

export interface ReferenceTypeCreateInput {
  type: string;
  display_name: string;
  instructions: string;
  value_hint: string;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
}

export interface ReferenceTypeUpdateInput {
  display_name?: string;
  instructions?: string;
  value_hint?: string;
  read_visibility?: "public" | "private";
  write_visibility?: "public" | "private";
}

export interface ReferenceTypeDeleteResult {
  deleted_type: string;
}

export interface ReferenceDetail {
  id: string;
  owner_id: string;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  type: string;
  name: string;
  description: string;
  instructions: string;
  value: Record<string, unknown>;
  attached_rooms_count: number;
  // Of those, rooms the viewer may not read, which are never named to them.
  // Counted only for whoever may manage the resource; zero for anyone else.
  hidden_rooms_count: number;
  packages: string[];
  created_at: string;
  // Resolved server-side and unfiltered by the type's visibility. Null when
  // the slug resolves to no type at all.
  type_display_name: string | null;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
  // Whether what is in it came with it, and so whether its page opens for
  // the viewer. Always true here: only a package's list withholds anything
  // (`PackageReference`).
  can_read: boolean;
}

/** A reference as a package lists it. Someone else's private item in a
 * package, which its owner cannot share, comes with `can_read` false and
 * what is in it null. */
export type PackageReference = Omit<ReferenceDetail, "instructions" | "value"> & {
  instructions: string | null;
  value: Record<string, unknown> | null;
};

export interface ReferenceCreateInput {
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  type: string;
  name: string;
  description: string;
  instructions: string;
  value: Record<string, unknown>;
}

export interface ReferenceUpdateInput {
  read_visibility?: "public" | "private";
  write_visibility?: "public" | "private";
  name?: string;
  description?: string;
  instructions?: string;
  value?: Record<string, unknown>;
}

export interface DocumentSummary {
  id: string;
  owner_id: string | null;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  name: string;
  description: string;
  instructions: string;
  attached_rooms_count: number;
  // Of those, rooms the viewer may not read, which are never named to them.
  // Counted only for whoever may manage the resource; zero for anyone else.
  hidden_rooms_count: number;
  packages: string[];
  scope: "global" | "room";
  room_id: string | null;
  created_by_agent_id: string | null;
  created_by_agent_name: string | null;
  created_at: string;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
  // Handing it to someone else: never for a document scoped to one room.
  can_transfer: boolean;
  // As on `ReferenceDetail`.
  can_read: boolean;
}

export interface DocumentDetail extends DocumentSummary {
  content: string;
}

/** A document as a package lists it, withheld as `PackageReference` is. */
export type PackageDocument = Omit<DocumentSummary, "instructions"> & {
  instructions: string | null;
};

// Whether the viewer may remove a document from a room it is in: delete it if
// it is room-scoped (its creator, the room's owner, a room admin or the
// platform operator), unlink it if it is attached (those taking part in the
// room, a room admin or the platform operator).

/** A document as listed in a room it is in. */
export interface RoomDocumentSummary extends DocumentSummary {
  can_remove: boolean;
}

/** A document as seen from a room it is in. */
export interface RoomDocumentDetail extends DocumentDetail {
  can_remove: boolean;
}

export interface DocumentCreateInput {
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  name: string;
  description: string;
  instructions: string;
  content: string;
}

export interface DocumentUpdateInput {
  read_visibility?: "public" | "private";
  write_visibility?: "public" | "private";
  name?: string;
  description?: string;
  instructions?: string;
  content?: string;
}

export interface ResourceRoom {
  room_id: string;
  room_name: string;
  // Whether the viewer may unlink the resource from this room: they take part
  // in it, or are a room admin or the platform operator.
  can_unlink: boolean;
}

export interface ResourceDeleteResult {
  deleted_id: string;
  detached_room_ids: string[];
  affected_package_ids?: string[];
}

export async function fetchReferenceTypes(): Promise<ReferenceTypeInfo[] | null> {
  return fetchJson<ReferenceTypeInfo[]>("/references/reference-types");
}

export async function fetchOwnedReferenceTypes(): Promise<
  ReferenceTypeDetail[] | null
> {
  return fetchJson<ReferenceTypeDetail[]>("/references/reference-types/owned");
}

// The `load*` calls below throw the server's reason, where their `fetch*`
// twins answer null: a list or page that failed to load says why rather than
// passing for an empty one.

export async function loadReferenceTypes(): Promise<ReferenceTypeInfo[]> {
  return jsonRequest<ReferenceTypeInfo[]>("/references/reference-types", "GET");
}

/** Every stored type the caller may read, with what they may do to each. */
export async function loadOwnedReferenceTypes(): Promise<ReferenceTypeDetail[]> {
  return jsonRequest<ReferenceTypeDetail[]>("/references/reference-types/owned", "GET");
}

export async function createReferenceType(
  input: ReferenceTypeCreateInput,
): Promise<ReferenceTypeDetail> {
  return jsonRequest<ReferenceTypeDetail>(
    "/references/reference-types",
    "POST",
    input,
  );
}

export async function updateReferenceType(
  type: string,
  input: ReferenceTypeUpdateInput,
): Promise<ReferenceTypeDetail> {
  return jsonRequest<ReferenceTypeDetail>(
    `/references/reference-types/${type}`,
    "PATCH",
    input,
  );
}

export async function deleteReferenceType(
  type: string,
): Promise<ReferenceTypeDeleteResult> {
  return jsonRequest<ReferenceTypeDeleteResult>(
    `/references/reference-types/${type}`,
    "DELETE",
  );
}

export async function fetchReferences(): Promise<ReferenceDetail[] | null> {
  return fetchJson<ReferenceDetail[]>("/references");
}

export async function fetchReference(id: string): Promise<ReferenceDetail | null> {
  return fetchJson<ReferenceDetail>(`/references/${id}`);
}

export async function loadReferences(): Promise<ReferenceDetail[]> {
  return jsonRequest<ReferenceDetail[]>("/references", "GET");
}

export async function loadReference(id: string): Promise<ReferenceDetail> {
  return jsonRequest<ReferenceDetail>(`/references/${id}`, "GET");
}

export async function createReference(
  input: ReferenceCreateInput,
): Promise<ReferenceDetail> {
  return jsonRequest<ReferenceDetail>("/references", "POST", input);
}

export async function updateReference(
  id: string,
  input: ReferenceUpdateInput,
): Promise<ReferenceDetail> {
  return jsonRequest<ReferenceDetail>(`/references/${id}`, "PATCH", input);
}

export async function deleteReference(id: string): Promise<ResourceDeleteResult> {
  return jsonRequest<ResourceDeleteResult>(`/references/${id}`, "DELETE");
}

export async function fetchReferenceRooms(id: string): Promise<ResourceRoom[] | null> {
  return fetchJson<ResourceRoom[]>(`/references/${id}/rooms`);
}

export async function loadReferenceRooms(id: string): Promise<ResourceRoom[]> {
  return jsonRequest<ResourceRoom[]>(`/references/${id}/rooms`, "GET");
}

export async function fetchRoomReferences(
  roomId: string,
): Promise<ReferenceDetail[] | null> {
  return fetchJson<ReferenceDetail[]>(`/rooms/${roomId}/references`);
}

export async function attachReferenceToRoom(
  roomId: string,
  referenceId: string,
): Promise<ReferenceDetail> {
  return jsonRequest<ReferenceDetail>(
    `/rooms/${roomId}/references/${referenceId}`,
    "POST",
  );
}

export async function detachReferenceFromRoom(
  roomId: string,
  referenceId: string,
): Promise<void> {
  const res = await gatewayFetch(`${BASE}/rooms/${roomId}/references/${referenceId}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

// ── Linked rooms ─────────────────────────────────────────────────────────────

export interface LinkedRoomDetail {
  target_room_id: string;
  target_room_name: string;
  target_room_description: string;
  label: string;
}

export interface InboundLinkedRoomDetail {
  source_room_id: string;
  source_room_name: string;
  source_room_description: string;
  label: string;
}

export async function fetchLinkedRooms(
  roomId: string,
): Promise<LinkedRoomDetail[] | null> {
  return fetchJson<LinkedRoomDetail[]>(`/rooms/${roomId}/linked-rooms`);
}

export async function fetchInboundLinkedRooms(
  roomId: string,
): Promise<InboundLinkedRoomDetail[] | null> {
  return fetchJson<InboundLinkedRoomDetail[]>(
    `/rooms/${roomId}/linked-rooms/inbound`,
  );
}

// ── Ecosystem graph ──────────────────────────────────────────────────────────

export type EcosystemNodeKind = "switch" | "agent_type" | "agent" | "bridge";

export interface EcosystemNode {
  id: string;
  kind: EcosystemNodeKind;
  label: string;
  sublabel: string;
  // Present on agent nodes only when the `ecosystem.show_owners` server flag
  // is ON; otherwise omitted so the "Show owners" toggle has nothing to show.
  owner_name?: string | null;
}

export interface EcosystemEdge {
  source: string;
  target: string;
}

export interface EcosystemGraphData {
  nodes: EcosystemNode[];
  edges: EcosystemEdge[];
  // Reflects the server flag. When false, owner data is withheld.
  show_owners: boolean;
}

export async function fetchEcosystemGraph(): Promise<EcosystemGraphData | null> {
  return fetchJson<EcosystemGraphData>("/ecosystem/graph");
}

export async function attachLinkedRoom(
  roomId: string,
  targetRoomId: string,
  label: string,
): Promise<LinkedRoomDetail> {
  return jsonRequest<LinkedRoomDetail>(
    `/rooms/${roomId}/linked-rooms`,
    "POST",
    { target_room_id: targetRoomId, label },
  );
}

export async function detachLinkedRoom(
  roomId: string,
  targetRoomId: string,
): Promise<void> {
  const res = await gatewayFetch(
    `${BASE}/rooms/${roomId}/linked-rooms/${targetRoomId}`,
    { method: "DELETE", credentials: "include" },
  );
  if (!res.ok) throw await failure(res);
}

export async function fetchDocuments(): Promise<DocumentSummary[] | null> {
  return fetchJson<DocumentSummary[]>("/documents");
}

export async function fetchDocument(id: string): Promise<DocumentDetail | null> {
  return fetchJson<DocumentDetail>(`/documents/${id}`);
}

export async function loadDocuments(): Promise<DocumentSummary[]> {
  return jsonRequest<DocumentSummary[]>("/documents", "GET");
}

export async function loadDocument(id: string): Promise<DocumentDetail> {
  return jsonRequest<DocumentDetail>(`/documents/${id}`, "GET");
}

export async function createDocument(
  input: DocumentCreateInput,
): Promise<DocumentDetail> {
  return jsonRequest<DocumentDetail>("/documents", "POST", input);
}

export async function updateDocument(
  id: string,
  input: DocumentUpdateInput,
): Promise<DocumentDetail> {
  return jsonRequest<DocumentDetail>(`/documents/${id}`, "PATCH", input);
}

export async function deleteDocument(id: string): Promise<ResourceDeleteResult> {
  return jsonRequest<ResourceDeleteResult>(`/documents/${id}`, "DELETE");
}

export async function fetchDocumentRooms(id: string): Promise<ResourceRoom[] | null> {
  return fetchJson<ResourceRoom[]>(`/documents/${id}/rooms`);
}

// ── Skills (MVP) ────────────────────────────────────────────────────────────

export interface SkillAttachedAgent {
  id: string;
  name: string;
  display_name?: string | null;
  controller_supports_skills?: boolean | null;
}

/** Why the viewer's agents hold this copy of a skill that is no longer shared,
 * and whose skill it was. The owner's name is null once that account is gone. */
export interface SkillKept {
  /** The original owner, whose skill this was. */
  owner_id?: string | null;
  owner_name: string | null;
  owner_in_workspace: boolean;
  kept_at: string | null;
  reason: "unshared" | "deleted" | "owner_left" | null;
}

export interface SkillSummary {
  id: string;
  slug: string;
  title: string;
  description: string;
  owner_id: string;
  owner_name?: string | null;
  owner_in_workspace?: boolean;
  /** "public" once its owner shared it with the workspace. */
  read_visibility?: "private" | "public";
  /** False for a skill someone else shares, and for a kept copy. */
  can_edit?: boolean;
  has_scripts?: boolean;
  /** The viewer's own agents that have it. */
  attached_agents_count: number;
  /** Other people's agents that have it, and how many people those are. Only
   * the owner is told; null for everyone else. */
  others_agents_count?: number | null;
  others_people_count?: number | null;
  kept?: SkillKept | null;
  /** Shown only because the viewer is a workspace admin and sharing is off:
   * view-only, to remove it. */
  hidden_by_sharing_off?: boolean;
  file_count: number;
  source_kind?: string | null;
  imported_at?: string | null;
  delivery_warning?: string | null;
  created_at: string;
  updated_at: string;
}

export interface SkillDetail extends SkillSummary {
  content: string;
  files: Record<string, string>;
  attached_agents: SkillAttachedAgent[];
  edited_since_import?: boolean;
}

export interface SkillCreateInput {
  slug: string;
  title?: string;
  description: string;
  content: string;
  files?: Record<string, string>;
}

export interface SkillUpdateInput {
  slug?: string;
  title?: string;
  description?: string;
  content?: string;
  files?: Record<string, string>;
}

export interface SkillLimitsResponse {
  upload_max_bytes: number;
  max_skill_bytes: number;
  max_file_bytes: number;
  max_total_bytes: number;
  max_extra_files: number;
  max_skills_per_agent: number;
}

export interface SkillImportSkippedFile {
  path: string;
  reason: string;
}

export interface SkillImportPreviewFile {
  path: string;
  size_bytes: number;
  runnable?: boolean;
}

export interface SkillReimportDiff {
  changed: number;
  added: number;
  removed: number;
}

export interface SkillImportConfirmation {
  requires_confirmation: true;
  preview_sha256: string;
  slug: string;
  suggested_slug: string;
  existing_skill_id?: string | null;
  title: string;
  description: string;
  source_kind: string;
  files: SkillImportPreviewFile[];
  total_size_bytes: number;
  skipped_files: SkillImportSkippedFile[];
}

export interface SkillReimportConfirmation {
  requires_confirmation: true;
  preview_sha256: string;
  skill_id: string;
  slug: string;
  title: string;
  source_kind: string;
  file_count: number;
  total_size_bytes: number;
  files: SkillImportPreviewFile[];
  diff: SkillReimportDiff;
  skipped_files: SkillImportSkippedFile[];
  renamed_from?: string | null;
  edited_since_import: boolean;
  description_preserved?: boolean;
  attached_agents: SkillAttachedAgent[];
}

export interface SkillReimportResult extends SkillDetail {
  diff: SkillReimportDiff;
  renamed_from?: string | null;
  skipped_files: SkillImportSkippedFile[];
}

export type WebSkillImportSource =
  | { kind: "zip"; file: File }
  /** A lone skill `.md` file, uploaded as a one-file folder holding SKILL.md. */
  | { kind: "md"; file: File }
  | {
      kind: "folder";
      folderName: string;
      entries: { path: string; file: File }[];
      skippedFiles?: SkillImportSkippedFile[];
    };

export async function loadSkillLimits(): Promise<SkillLimitsResponse> {
  return jsonRequest<SkillLimitsResponse>("/skills/limits", "GET");
}

/** The viewer's skills, and with `all` the ones other people in the workspace
 * share. Kept copies are listed only with `includeKept`, which only the
 * Library list asks for: nothing that attaches may offer one. */
export async function loadSkills(
  scope: "mine" | "all" | "hidden" = "mine",
  /** Add the copies the viewer keeps of skills other people stopped sharing: the Library list only. */
  { includeKept = false }: { includeKept?: boolean } = {},
): Promise<SkillSummary[]> {
  return jsonRequest<SkillSummary[]>(`/skills?scope=${scope}${includeKept ? "&include_kept=true" : ""}`, "GET");
}

export interface SkillSharingSetting {
  members_can_share_skills: boolean;
  /** For an admin asking with `impact`: the agents turning sharing off would
   * affect. Null otherwise. */
  agents_affected?: number | null;
}

/** Whether the workspace lets members share skills; with `impact`, an admin
 * also learns how many agents turning it off would affect. */
export async function loadSkillSharingSetting(impact = false): Promise<SkillSharingSetting> {
  return jsonRequest<SkillSharingSetting>(
    `/skills/sharing-setting${impact ? "?impact=true" : ""}`,
    "GET",
  );
}

export async function setSkillSharingSetting(on: boolean): Promise<SkillSharingSetting> {
  return jsonRequest<SkillSharingSetting>("/skills/sharing-setting", "PUT", {
    members_can_share_skills: on,
  });
}

export interface SkillRemovalPreview {
  title: string;
  agents_count: number;
  people_count: number;
}

export interface SkillRemovalResult {
  agents_count: number;
  people_count: number;
  /** False when its owner made it private a moment before. */
  source_deleted: boolean;
  /** Not removed, because its owner made it private just before: they still have it. */
  owner_kept?: boolean;
  /** Whose skill it was; null once that account is gone. */
  owner_name?: string | null;
}

export interface SkillRemovalNotice {
  id: string;
  skill_id: string;
  skill_title: string;
  skill_slug: string;
  was_owner: boolean;
  agents: { id: string; name: string }[];
  removed_at: string;
}

export async function previewSkillRemoval(id: string): Promise<SkillRemovalPreview> {
  return jsonRequest<SkillRemovalPreview>(`/skills/${encodeURIComponent(id)}/removal-preview`, "GET");
}

export async function removeSkillFromWorkspace(id: string): Promise<SkillRemovalResult> {
  return jsonRequest<SkillRemovalResult>(
    `/skills/${encodeURIComponent(id)}/remove-from-workspace`,
    "POST",
  );
}

export async function loadSkillRemovalNotices(): Promise<SkillRemovalNotice[]> {
  return jsonRequest<SkillRemovalNotice[]>("/skills/removal-notices", "GET");
}

export async function dismissSkillRemovalNotice(id: string): Promise<void> {
  const res = await gatewayFetch(`${BASE}/skills/removal-notices/${encodeURIComponent(id)}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

export async function shareSkill(id: string): Promise<SkillDetail> {
  return jsonRequest<SkillDetail>(`/skills/${encodeURIComponent(id)}/share`, "POST");
}

export async function unshareSkill(id: string): Promise<SkillDetail> {
  return jsonRequest<SkillDetail>(`/skills/${encodeURIComponent(id)}/unshare`, "POST");
}

/** A private copy of a skill the viewer can read, in their own Library. */
export async function duplicateSkill(id: string): Promise<SkillDetail> {
  return jsonRequest<SkillDetail>(`/skills/${encodeURIComponent(id)}/duplicate`, "POST");
}

export async function loadSkill(id: string): Promise<SkillDetail> {
  return jsonRequest<SkillDetail>(`/skills/${encodeURIComponent(id)}`, "GET");
}

export async function createSkill(input: SkillCreateInput): Promise<SkillDetail> {
  const res = await gatewayFetch(
    `${BASE}/skills`,
    {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as SkillDetail;
}

export async function updateSkill(id: string, input: SkillUpdateInput): Promise<SkillDetail> {
  const res = await gatewayFetch(
    `${BASE}/skills/${encodeURIComponent(id)}`,
    {
      method: "PATCH",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as SkillDetail;
}

function buildWebImportFormData(
  source: WebSkillImportSource,
  fields: Record<string, string>,
): FormData {
  const form = new FormData();
  for (const [k, v] of Object.entries(fields)) {
    form.append(k, v);
  }
  if (source.kind === "zip") {
    form.append("file", source.file, source.file.name);
    return form;
  }
  if (source.kind === "md") {
    // No folder_name: a SKILL.md with no name of its own must not be named
    // after the file. The server falls back to "imported-skill" instead.
    form.append("paths", "SKILL.md");
    form.append("files", source.file, "SKILL.md");
    return form;
  }
  form.append("folder_name", source.folderName);
  if (source.skippedFiles && source.skippedFiles.length > 0) {
    form.append("locally_skipped", JSON.stringify(source.skippedFiles));
  }
  for (const entry of source.entries) {
    form.append("paths", entry.path);
    form.append("files", entry.file, entry.file.name);
  }
  return form;
}

export async function importSkill(
  source: WebSkillImportSource,
  opts: {
    preview?: boolean;
    confirm?: boolean;
    confirmSkipped?: boolean;
    previewSha256?: string;
    signal?: AbortSignal;
  } = {},
): Promise<SkillImportConfirmation | SkillDetail> {
  const form = buildWebImportFormData(source, {
    ...(opts.preview ? { preview: "true" } : {}),
    ...(opts.confirm ? { confirm: "true" } : {}),
    ...(opts.confirmSkipped ? { confirm_skipped: "true" } : {}),
    ...(opts.previewSha256 ? { preview_sha256: opts.previewSha256 } : {}),
  });
  const res = await gatewayFetch(
    `${BASE}/skills/import`,
    {
      method: "POST",
      credentials: "include",
      body: form,
      signal: opts.signal,
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as SkillImportConfirmation | SkillDetail;
}

export async function reimportSkill(
  skillId: string,
  source: WebSkillImportSource,
  opts: { confirm?: boolean; previewSha256?: string; signal?: AbortSignal } = {},
): Promise<SkillReimportConfirmation | SkillReimportResult> {
  const endpoint = `/skills/${encodeURIComponent(skillId)}/reimport`;
  const form = buildWebImportFormData(source, {
    confirm: opts.confirm ? "true" : "false",
    ...(opts.previewSha256 ? { preview_sha256: opts.previewSha256 } : {}),
  });
  const res = await gatewayFetch(
    `${BASE}${endpoint}`,
    {
      method: "POST",
      credentials: "include",
      body: form,
      signal: opts.signal,
    },
    LONG_REQUEST_TIMEOUT_MS,
  );
  if (!res.ok) throw await failure(res);
  return (await res.json()) as SkillReimportConfirmation | SkillReimportResult;
}

export async function deleteSkill(id: string): Promise<void> {
  const res = await gatewayFetch(`${BASE}/skills/${encodeURIComponent(id)}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

export async function loadAgentSkills(agentId: string): Promise<SkillSummary[]> {
  return jsonRequest<SkillSummary[]>(`/agents/${encodeURIComponent(agentId)}/skills`, "GET");
}

export async function attachAgentSkill(agentId: string, skillId: string): Promise<SkillSummary> {
  return jsonRequest<SkillSummary>(
    `/agents/${encodeURIComponent(agentId)}/skills/${encodeURIComponent(skillId)}`,
    "POST",
  );
}

export async function detachAgentSkill(agentId: string, skillId: string): Promise<void> {
  const res = await gatewayFetch(
    `${BASE}/agents/${encodeURIComponent(agentId)}/skills/${encodeURIComponent(skillId)}`,
    {
      method: "DELETE",
      credentials: "include",
    },
  );
  if (!res.ok) throw await failure(res);
}

export async function loadDocumentRooms(id: string): Promise<ResourceRoom[]> {
  return jsonRequest<ResourceRoom[]>(`/documents/${id}/rooms`, "GET");
}

export async function fetchRoomDocuments(
  roomId: string,
): Promise<RoomDocumentSummary[] | null> {
  return fetchJson<RoomDocumentSummary[]>(`/rooms/${roomId}/documents`);
}

export async function fetchRoomDocument(
  roomId: string,
  documentId: string,
): Promise<RoomDocumentDetail | null> {
  return fetchJson<RoomDocumentDetail>(`/rooms/${roomId}/documents/${documentId}`);
}

export async function attachDocumentToRoom(
  roomId: string,
  documentId: string,
): Promise<DocumentDetail> {
  return jsonRequest<DocumentDetail>(
    `/rooms/${roomId}/documents/${documentId}`,
    "POST",
  );
}

export async function detachDocumentFromRoom(
  roomId: string,
  documentId: string,
): Promise<void> {
  const res = await gatewayFetch(`${BASE}/rooms/${roomId}/documents/${documentId}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

// ── Packages ─────────────────────────────────────────────────────────────────

export interface PackageDetail {
  id: string;
  owner_id: string;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  name: string;
  description: string;
  instructions: string;
  references_count: number;
  documents_count: number;
  attached_rooms_count: number;
  // Of those, rooms the viewer may not read, which are never named to them.
  // Counted only for whoever may manage the resource; zero for anyone else.
  hidden_rooms_count: number;
  created_at: string;
  // Whether the caller may open the package. Only a room's package list
  // includes packages the caller cannot read.
  can_read: boolean;
  // What the caller may do to it, as the server decides it. `can_edit` is
  // writing it; `can_manage` is deleting it, changing who may see or change
  // it, and handing it to someone else.
  can_edit: boolean;
  can_manage: boolean;
}

export interface PackageCreateInput {
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  name: string;
  description: string;
  instructions: string;
}

export interface PackageUpdateInput {
  read_visibility?: "public" | "private";
  write_visibility?: "public" | "private";
  name?: string;
  description?: string;
  instructions?: string;
}

export interface PackageMemberRemoveResult {
  package_id: string;
  member_id: string;
  // The rooms that lost sight of the member, of those the viewer may read.
  affected_room_ids: string[];
  affected_room_names: string[];
  // How many more did among rooms the viewer may not read, never named.
  hidden_affected_rooms_count: number;
}

export async function fetchPackages(): Promise<PackageDetail[] | null> {
  return fetchJson<PackageDetail[]>("/packages");
}

export async function fetchPackage(id: string): Promise<PackageDetail | null> {
  return fetchJson<PackageDetail>(`/packages/${id}`);
}

export async function loadPackages(): Promise<PackageDetail[]> {
  return jsonRequest<PackageDetail[]>("/packages", "GET");
}

export async function loadPackage(id: string): Promise<PackageDetail> {
  return jsonRequest<PackageDetail>(`/packages/${id}`, "GET");
}

export async function createPackage(
  input: PackageCreateInput,
): Promise<PackageDetail> {
  return jsonRequest<PackageDetail>("/packages", "POST", input);
}

export async function updatePackage(
  id: string,
  input: PackageUpdateInput,
): Promise<PackageDetail> {
  return jsonRequest<PackageDetail>(`/packages/${id}`, "PATCH", input);
}

export async function deletePackage(id: string): Promise<ResourceDeleteResult> {
  return jsonRequest<ResourceDeleteResult>(`/packages/${id}`, "DELETE");
}

export async function fetchPackageRooms(id: string): Promise<ResourceRoom[] | null> {
  return fetchJson<ResourceRoom[]>(`/packages/${id}/rooms`);
}

export async function loadPackageRooms(id: string): Promise<ResourceRoom[]> {
  return jsonRequest<ResourceRoom[]>(`/packages/${id}/rooms`, "GET");
}

export async function fetchPackageReferences(
  id: string,
): Promise<PackageReference[] | null> {
  return fetchJson<PackageReference[]>(`/packages/${id}/references`);
}

export async function fetchPackageDocuments(
  id: string,
): Promise<PackageDocument[] | null> {
  return fetchJson<PackageDocument[]>(`/packages/${id}/documents`);
}

export async function loadPackageReferences(id: string): Promise<PackageReference[]> {
  return jsonRequest<PackageReference[]>(`/packages/${id}/references`, "GET");
}

export async function loadPackageDocuments(id: string): Promise<PackageDocument[]> {
  return jsonRequest<PackageDocument[]>(`/packages/${id}/documents`, "GET");
}

export async function addReferenceToPackage(
  packageId: string,
  referenceId: string,
): Promise<void> {
  const res = await gatewayFetch(
    `${BASE}/packages/${packageId}/references/${referenceId}`,
    { method: "POST", credentials: "include" },
  );
  if (!res.ok) throw await failure(res);
}

export async function removeReferenceFromPackage(
  packageId: string,
  referenceId: string,
): Promise<PackageMemberRemoveResult> {
  return jsonRequest<PackageMemberRemoveResult>(
    `/packages/${packageId}/references/${referenceId}`,
    "DELETE",
  );
}

export async function addDocumentToPackage(
  packageId: string,
  documentId: string,
): Promise<void> {
  const res = await gatewayFetch(
    `${BASE}/packages/${packageId}/documents/${documentId}`,
    { method: "POST", credentials: "include" },
  );
  if (!res.ok) throw await failure(res);
}

export async function removeDocumentFromPackage(
  packageId: string,
  documentId: string,
): Promise<PackageMemberRemoveResult> {
  return jsonRequest<PackageMemberRemoveResult>(
    `/packages/${packageId}/documents/${documentId}`,
    "DELETE",
  );
}

export async function fetchRoomPackages(
  roomId: string,
): Promise<PackageDetail[] | null> {
  return fetchJson<PackageDetail[]>(`/rooms/${roomId}/packages`);
}

export async function attachPackageToRoom(
  roomId: string,
  packageId: string,
): Promise<PackageDetail> {
  return jsonRequest<PackageDetail>(
    `/rooms/${roomId}/packages/${packageId}`,
    "POST",
  );
}

export async function detachPackageFromRoom(
  roomId: string,
  packageId: string,
): Promise<void> {
  const res = await gatewayFetch(`${BASE}/rooms/${roomId}/packages/${packageId}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

// ── Templates ────────────────────────────────────────────────────────────────

/** What a template is for, from the server's fixed list. */
export type TemplateUseCase =
  | "engineering"
  | "product"
  | "support"
  | "research"
  | "ops"
  | "personal"
  | "sales"
  | "marketing";

export interface TemplateSummary {
  id: string;
  /** Null for a template that comes with Switch. */
  owner_id: string | null;
  owner_name: string | null;
  /** Whether the owner is still in the workspace; false once they have left
   * (or when there is no owner), when only the platform operator can change it. */
  owner_in_workspace: boolean;
  /** Comes with Switch: on every workspace, and changed by nobody. */
  official: boolean;
  name: string;
  description: string;
  kind: string;
  /** Null when nobody said. */
  use_case: TemplateUseCase | null;
  /** How many agents and rooms its document describes, conditional ones
   * included; null for a document the server could not read. */
  agent_count: number | null;
  room_count: number | null;
  read_visibility: "public" | "private";
  write_visibility: "public" | "private";
  /** What the signed-in user may do with it, as the server judges it. */
  can_edit: boolean;
  can_manage: boolean;
  /** Why a person should not run it by hand (switch-buddy, which Switch
   * Console sets up itself); null when nothing stands in the way. */
  run_blocked_reason: string | null;
  /** How many times it has been run in this workspace, since runs were
   * first counted, and when last (ISO 8601); null if never. */
  run_count: number;
  last_run_at: string | null;
  version: number;
  size_bytes: number;
  created_at: string;
  updated_at: string;
}

export interface TemplateDetail extends TemplateSummary {
  content: string;
}

export interface TemplateCreateInput {
  name: string;
  description: string;
  kind: string;
  content: string;
  use_case: TemplateUseCase | null;
  read_visibility?: "public" | "private";
  write_visibility?: "public" | "private";
}

export interface TemplateUpdateInput {
  name?: string;
  description?: string;
  kind?: string;
  content?: string;
  /** Null clears it; left out, it stays as it is. */
  use_case?: TemplateUseCase | null;
  read_visibility?: "public" | "private";
  write_visibility?: "public" | "private";
}

export interface TemplateDeleteResult {
  deleted_id: string;
}

export interface TemplateFilter {
  /** Matched by the server against name and description. */
  q?: string;
  kind?: string;
  owner_id?: string;
}

/** The templates the signed-in user may see, narrowed on the server, or an
 * error carrying the server's reason. */
export async function fetchTemplates(
  filter: TemplateFilter = {},
): Promise<TemplateSummary[]> {
  const params = new URLSearchParams();
  const q = filter.q?.trim();
  if (q) params.set("q", q);
  if (filter.kind) params.set("kind", filter.kind);
  if (filter.owner_id) params.set("owner_id", filter.owner_id);
  const qs = params.toString();
  return jsonRequest<TemplateSummary[]>(`/templates${qs ? `?${qs}` : ""}`, "GET");
}

/** One template, or an error carrying the server's reason (403, 404, or the
 * network), which the page shows as it is. */
export async function fetchTemplate(id: string): Promise<TemplateDetail> {
  return jsonRequest<TemplateDetail>(`/templates/${id}`, "GET");
}

export async function createTemplate(
  input: TemplateCreateInput,
): Promise<TemplateDetail> {
  return jsonRequest<TemplateDetail>("/templates", "POST", input);
}

export async function updateTemplate(
  id: string,
  input: TemplateUpdateInput,
): Promise<TemplateDetail> {
  return jsonRequest<TemplateDetail>(`/templates/${id}`, "PATCH", input);
}

export async function deleteTemplate(id: string): Promise<TemplateDeleteResult> {
  return jsonRequest<TemplateDeleteResult>(`/templates/${id}`, "DELETE");
}

/** The stored document itself, exactly as uploaded — for download and copy. */
export async function fetchTemplateContent(id: string): Promise<string> {
  const res = await gatewayFetch(`${BASE}/templates/${id}/content`);
  if (!res.ok) throw await failure(res);
  // Decoded without BOM stripping: `text()` drops a leading byte order mark,
  // and the download promises the stored bytes.
  return new TextDecoder("utf-8", { ignoreBOM: true }).decode(
    await res.arrayBuffer(),
  );
}

export interface TemplateFinding {
  code: string;
  message: string;
  subject: string | null;
  blocking: boolean;
}

export interface TemplateValidation {
  ok: boolean;
  /** The server refuses an upload of this document. */
  blocked: boolean;
  errors: TemplateFinding[];
  warnings: TemplateFinding[];
}

/**
 * Check a document without storing it.
 *
 * Mostly advisory — but `blocked` is not. The server refuses an upload that
 * is not YAML at all, so a form that ignored it would offer a button that
 * always fails.
 */
export async function validateTemplate(
  content: string,
): Promise<TemplateValidation> {
  return jsonRequest<TemplateValidation>("/templates/validate", "POST", {
    content,
  });
}

// ── Workspace usage and budgets ─────────────────────────────────────────────

export interface CurrentTenant {
  id: string;
  slug: string;
  name: string;
  role: string;
  // Whether the caller may manage the workspace: an admin membership,
  // `org_admin` of its organization, or the operator bit.
  administers: boolean;
  // Whether they may delete it: an admin membership of their own, which the
  // organization admin's and the operator's reach do not count as, and never
  // the server's default workspace.
  can_delete: boolean;
  // Whether they may set a retention window and erase people's data: their
  // own admin membership, as for deleting it.
  can_manage_data_protection: boolean;
  // Whether its organization's members come from a directory. Then its
  // workspace and its members are not changed here.
  members_from_directory: boolean;
}

export type UsageMetric =
  | "messages"
  | "turns"
  | "input_tokens"
  | "output_tokens"
  | "cache_read_tokens"
  | "cache_write_tokens";

export const USAGE_METRICS: UsageMetric[] = [
  "messages",
  "turns",
  "input_tokens",
  "output_tokens",
  "cache_read_tokens",
  "cache_write_tokens",
];

// Messages and turns are not counted per model, so a budget on them covers
// every model and the server refuses one that names a model.
export const PER_MODEL_METRICS: UsageMetric[] = [
  "input_tokens",
  "output_tokens",
  "cache_read_tokens",
  "cache_write_tokens",
];

export interface UsageTotal {
  metric: UsageMetric;
  client_id: string;
  // Null when the client has since been deleted; its spend still counts.
  client_name: string | null;
  client_type: string | null;
  model: string;
  amount: number;
}

// The server's bounds on a budget: at most a leap year, and at most the largest
// integer a JavaScript number holds exactly.
export const MAX_BUDGET_PERIOD_HOURS = 8784;
export const MAX_BUDGET_AMOUNT = Number.MAX_SAFE_INTEGER;

export interface Budget {
  id: string;
  // Null covers every agent in the workspace.
  agent_id: string | null;
  agent_name: string | null;
  metric: UsageMetric;
  // Empty covers every model.
  model: string;
  amount_limit: number;
  period_hours: number;
  spent: number;
  resets_at: string;
  exhausted: boolean;
}

export interface BudgetCreate {
  agent_id: string | null;
  metric: UsageMetric;
  model: string;
  amount_limit: number;
  period_hours: number;
}

export interface BudgetUpdate {
  amount_limit: number;
  period_hours: number;
}

export async function fetchCurrentTenant(): Promise<CurrentTenant | null> {
  return fetchJson<CurrentTenant>("/tenants/current");
}

/** The current workspace as the server sees the caller in it. Throws rather
 * than answering null: what the dashboard lets someone open is worked out
 * from it, so a failed read must not look like "not an admin". */
export async function loadCurrentTenant(): Promise<CurrentTenant> {
  return jsonRequest<CurrentTenant>("/tenants/current", "GET");
}

export async function fetchFeatureFlags(): Promise<FeatureFlags> {
  const { flags } = await jsonRequest<{ flags: FeatureFlagState[] }>("/feature-flags", "GET");
  return featureFlagsFrom(flags);
}

export async function fetchUsage(
  tenantId: string,
  since: Date,
  until: Date,
): Promise<UsageTotal[] | null> {
  const params = new URLSearchParams({
    since: since.toISOString(),
    until: until.toISOString(),
  });
  return fetchJson<UsageTotal[]>(`/tenants/${tenantId}/usage?${params}`);
}

export async function fetchBudgets(tenantId: string): Promise<Budget[] | null> {
  return fetchJson<Budget[]>(`/tenants/${tenantId}/budgets`);
}

export async function createBudget(tenantId: string, body: BudgetCreate): Promise<Budget> {
  return jsonRequest<Budget>(`/tenants/${tenantId}/budgets`, "POST", body);
}

export async function updateBudget(
  tenantId: string,
  budgetId: string,
  body: BudgetUpdate,
): Promise<Budget> {
  return jsonRequest<Budget>(`/tenants/${tenantId}/budgets/${budgetId}`, "PUT", body);
}

export async function deleteBudget(tenantId: string, budgetId: string): Promise<void> {
  const res = await gatewayFetch(`${BASE}/tenants/${tenantId}/budgets/${budgetId}`, {
    method: "DELETE",
    credentials: "include",
  });
  if (!res.ok) throw await failure(res);
}

// ── Service connections and grants ───────────────────────────────────────────

/** A grant giving an agent access to its owner's connection to a service. */
export interface ServiceGrant {
  /** Made for another account than the one connected now, so it gives no
   * access until it is made again. */
  account_changed: boolean;
  service: string;
  name: string;
  access: "read" | "write";
  tool_mode: "allow" | "deny";
  tools: string[];
  destructive_mode?: "off" | "allow";
  allowed_destructive_tools?: string[];
  effective_tools: string[];
  resources: Record<string, unknown>;
  /** For a grant that names repositories (GitHub's), each one its owner
   * chose and whether it is reached now; null for one that names none, or
   * was made before Switch kept them. */
  reach: GrantReach | null;
  /** What the grant lets the agent do, in a sentence. */
  summary: string;
}

/** Why a repository a grant chose is not reached now, each with its own fix. */
export type MissingReason =
  | "not_in_installation"
  | "app_not_installed"
  | "sso_hidden"
  | "suspended"
  | "other_account"
  | "not_writable"
  | "unreachable";

export interface GrantRepository {
  id: number;
  /** "owner/name"; null for one Switch has not seen the name of. */
  name: string | null;
  state: "ok" | "missing";
  reason: MissingReason | null;
  /** Where on GitHub a missing one is fixed, where there is such a place. */
  fix_url: string | null;
}

export interface GrantReach {
  /** ok: every repository is reached; partial: some; no_access: none. */
  state: "ok" | "partial" | "no_access";
  repositories: GrantRepository[];
  checked_at: string | null;
}

export interface ServiceGrants {
  grants: ServiceGrant[];
  /** Whether anyone can address the agent, and so use its grants. */
  addressing_open: boolean;
}

/** The agent's grants; only its owner may read them. */
export async function fetchServiceGrants(agentId: string): Promise<ServiceGrants> {
  return jsonRequest<ServiceGrants>(`/agents/${agentId}/service-grants`, "GET");
}

/**
 * Create or replace the agent's grant on a service. `warning` is set when
 * what the old grant gave out stays usable for a while.
 */
export async function setServiceGrant(
  agentId: string,
  service: string,
  grant: {
    access: "read" | "write" | null;
    resources: Record<string, unknown>;
    destructive_mode?: "off" | "allow";
    allowed_destructive_tools?: string[];
  },
): Promise<{ grant: ServiceGrant; warning: string | null }> {
  // An on/off grant names no level: Switch gives it the connection's.
  const body =
    grant.access === null
      ? { resources: grant.resources }
      : {
          access: grant.access,
          resources: grant.resources,
          ...(grant.destructive_mode !== undefined
            ? { destructive_mode: grant.destructive_mode }
            : {}),
          ...(grant.allowed_destructive_tools !== undefined
            ? { allowed_destructive_tools: grant.allowed_destructive_tools }
            : {}),
        };
  return jsonRequest(`/agents/${agentId}/service-grants/${service}`, "PUT", body);
}

/** Check the grant with its service now: a repository added back on GitHub
 * is reached again. Switch asks the service at most every 30 seconds. */
export async function checkServiceGrant(agentId: string, service: string): Promise<{ grant: ServiceGrant }> {
  return jsonRequest(`/agents/${agentId}/service-grants/${service}/check`, "POST");
}

/** Forget repositories the grant chose and no longer reaches; at least one stays. */
export async function dropServiceGrantRepositories(
  agentId: string,
  service: string,
  repositoryIds: number[],
): Promise<{ grant: ServiceGrant }> {
  return jsonRequest(`/agents/${agentId}/service-grants/${service}/drop`, "POST", {
    repository_ids: repositoryIds,
  });
}

/** A catalog service, with the signed-in person's connection to it. */
/**
 * Whether the service is GitHub reached through the Switch GitHub App, whose
 * grants name repositories and a level. GitHub connected with a pasted token
 * is on or off for an agent, like any service that hands out the owner's own
 * token.
 */
export function githubThroughApp(service: Pick<ServiceConnection, "slug" | "pass_through">): boolean {
  return service.slug === "github" && !service.pass_through;
}

/** Who allows Switch's address at the vendor, where, the vendor's page on it,
 * and the address itself. */
export interface WebAllowList {
  admin: string;
  steps: string;
  docs: string;
  callback_url: string;
}

/** The level a person connects a service at. */
export type ConnectLevel = "read" | "write";

export interface ServiceConnection {
  slug: string;
  name: string;
  /** Null for a custom connector filed under none. */
  category: string | null;
  description: string;
  enabled: boolean;
  beta?: boolean;
  connectable: boolean;
  /** Why the service cannot be granted to agents on this server; null when it can. */
  unavailable_reason: string | null;
  /** Whether it waits on the server's operator setting up its app under Connectors. */
  /** Why a person cannot sign in to it here though pasting a credential
   * connects it (GitHub with no App set up); null where signing in works. */
  sign_in_unavailable_reason: string | null;
  server_setup_needed: boolean;
  /** Whose app it signs in through here: the workspace's organization's own, or the server's. */
  app_source: "organization" | "server";
  /** GitHub only: the App it signs in through, as its URL names it; absent from older servers. */
  github_app_slug?: string | null;
  /**
   * Whose registered app a sign-in goes through, for a connector whose app
   * the server's operator or an organization registers at the vendor; null
   * for any other, and absent from older servers.
   */
  sign_in_app?: "organization" | "server" | null;
  /** Whether that app is the server's and the vendor is still reviewing it, so its sign-in page warns it is unverified. */
  app_in_review?: boolean;
  /**
   * Why it can be granted for reading only here (its GitHub App lacks the
   * write permissions), said beside the write choice it disables; null where
   * writing can be granted too.
   */
  read_only_reason: string | null;
  status: "not_connected" | "active" | "needs_reauthorization";
  /**
   * Whether a grant hands the agent the owner's own token: on or off, at the
   * connection's level. False for GitHub through its App, whose grant names
   * repositories; true for GitHub connected with a pasted token.
   */
  pass_through: boolean;
  /**
   * Whether a pass-through grant still names Read or Write: the service lists
   * its tools by level, and a Read grant is offered only the reading ones.
   */
  grant_levels: boolean;
  /** Whether those levels follow the vendor's own labels on its tools, not lists in Switch. */
  levels_from_vendor: boolean;
  /** The longest a token handed out lives, in seconds; null when the catalog does not say. */
  token_lifetime: number | null;
  /** What a person pastes to connect a service connected with a key, and
   * where they make one; null for any other. */
  key: ServiceKeyForm | null;
  /** `none`: a custom connector to a server that takes no credentials. */
  auth_type: "oauth" | "api_key" | "none";
  /** Whether the server can grant it here; `unavailable_reason` says why not. */
  configured: boolean;
  unavailable_code: string | null;
  /** Who makes it, and its own pages; null for one not built yet. A custom one may name only some pages. */
  publisher: string | null;
  links: CustomLinks | null;
  /** The vendor's MCP servers its agents' sessions call, if any. */
  mcp_urls: string[];
  /** Whether it is on in this workspace. */
  workspace_enabled: boolean;
  /** The workspace's organization locked it on or off, out of the workspace admin's reach. */
  organization_locked: boolean;
  /** Which setting `workspace_enabled` comes from; null where workspaces have no switch. */
  decided_by: WorkspaceServiceDecider | null;
  /** Whether a sign-in can start and finish here in the browser; false where
   * it returns only to Switch Console, and for a key. */
  web_sign_in: boolean;
  /** What the vendor's admin must allow before a web sign-in comes back
   * here, with this server's address to allow; null where nothing is. */
  web_allow_list: WebAllowList | null;
  /** Whether the dashboard can also sign in with a manual step (paste the
   * address back), which needs no admin approval at the vendor. */
  manual_sign_in: boolean;
  /** What a person picks before signing in or pasting (a vendor's site),
   * each from its fixed list; null where nothing is asked. */
  sign_in_choices: ServiceKeyField[] | null;
  /** What a person may paste in place of signing in (a token, or keys);
   * empty where the service takes none here. */
  paste: ServicePasteMethod[];
  /** Why the connection must be reconnected, where it must: `token_refused`
   * and `token_never_expires` ask for a new pasted credential, and
   * `sign_in_unavailable` for one in place of a sign-in this server can no
   * longer make. */
  reconnect_code: string | null;
  reconnect_reason: string | null;
  /** The level the person allowed when connecting; null while not connected. */
  consent: "read" | "write" | null;
  /** The levels it can be connected at, lowest first; a sign-in naming none
   * asks for the highest. Absent from older servers. */
  connect_levels?: ConnectLevel[];
  /** The connectors that replace this one: it is no longer connected anew,
   * and its connection keeps working until disconnected. Absent from older
   * servers. */
  replaced_by?: string[];
  /** What its levels leave out, in one line for people to read (the server's
   * access profile, such as Drive's own files only); null for most, absent
   * from older servers. */
  access_limit?: string | null;
  /** The connector app it signs in through, as Connector apps lists it: its
   * own, or the one it shares (Google Docs signs in through Google
   * Workspace's). Absent from older servers. */
  app?: { slug: string; name: string };
  /** The account connected, as the vendor names it. */
  external_identity: string | null;
  /** Whether the person may disconnect it: their own, while they have one. */
  can_revoke: boolean;
  /** How the person connected, and what they picked (a site); null while
   * not connected. */
  method: "oauth" | "token" | "keys" | null;
  choices: Record<string, string> | null;
  /** What a pasted credential reaches, said in place of an access level;
   * null for a sign-in. */
  access_note: string | null;
  /** A remote MCP server added in the workspace; null for a catalogue connector. */
  custom: CustomConnectorFacts | null;
}

/** A credential a person may paste in place of signing in: its fields, and
 * whether it ends on a date the vendor holds or only when revoked. */
export interface ServicePasteMethod {
  method: "token" | "keys";
  label: string;
  fields: ServiceKeyField[];
  help_url: string | null;
  /** The vendor's form for a new one, already filled in for Switch, where it offers one. */
  create_url: string | null;
  /** The vendor's page listing the ones a person has made, where one is deleted. */
  manage_url: string | null;
  /** One short line for what the vendor's form gets wrong most often. */
  tip: string | null;
  expires: "vendor" | "never";
  access_note: string;
}

/** One value a person pastes (a key: secret) or picks (a site, among `choices`) to connect. */
export interface ServiceKeyField {
  name: string;
  label: string;
  secret: boolean;
  help: string | null;
  choices: string[] | null;
  /** On a sign-in choice: the app pins it, so `choices` holds its one value. */
  pinned?: boolean;
}

export interface ServiceKeyForm {
  fields: ServiceKeyField[];
  help_url: string | null;
}

/** Every catalog service and the signed-in person's connection to it. */
export async function fetchServiceConnections(): Promise<ServiceConnection[]> {
  return (await jsonRequest<{ connections: ServiceConnection[] }>("/service-connections", "GET"))
    .connections;
}

/** Why nobody in a workspace can use a service: `UnavailableCode` in
 * `core/switch_core/connections/broker.py`. A server newer than this
 * dashboard may send one it doesn't know yet. */
export type UnavailableCode =
  | "coming_soon"
  | "switched_off"
  | "needs_https"
  | "needs_public_url"
  | "app_not_set_up"
  | "not_set_up"
  | "organization_app_unusable"
  | "not_fully_set_up"
  | "key_never_expires";

/** Which setting decides whether a service is on in the workspace. */
export type WorkspaceServiceDecider =
  | "organization_locked"
  | "workspace"
  | "organization_default"
  | "workspace_default";

/** A catalog service as the workspace's settings show it: on or off here, and why. */
export interface WorkspaceService {
  slug: string;
  name: string;
  category: string;
  description: string;
  auth_type: ServiceConnection["auth_type"];
  enabled: boolean;
  decided_by: WorkspaceServiceDecider;
  organization_locked: boolean;
  /** The organization's unlocked setting, which applies once the workspace drops its own; null where it has none. */
  organization_default: boolean | null;
  /** Whether the caller may switch it here: an admin, on a service the organization has not locked. */
  can_change: boolean;
  /** Who made the setting that decides it; null for the workspace's default or a deleted account. */
  updated_by_name: string | null;
  updated_at: string | null;
  /** Whether the workspace's admin set it themselves. */
  workspace_set: boolean;
  /** Whose app it signs in through here: the workspace's organization's own, or the server's. */
  app_source: "organization" | "server";
  /** Why nobody here can use it whatever the switch says; null when they can. */
  unavailable_reason: string | null;
  unavailable_code: string | null;
  /** How many people have connected it and agents are granted it; null for anyone but an admin. */
  connected_members: number | null;
  granted_agents: number | null;
  /** The connectors that replace it, each switched on its own; absent from older servers. */
  replaced_by?: string[];
}

export interface WorkspaceServices {
  /** Whether the caller administers the workspace, and so may switch what isn't locked. */
  can_change: boolean;
  /** Whether a service nobody has set is on here. */
  on_by_default: boolean;
  /** The workspace's organization, where it has a say in connectors; null where it has none. */
  organization_name: string | null;
  services: WorkspaceService[];
}

export async function fetchWorkspaceServices(): Promise<WorkspaceServices> {
  return jsonRequest<WorkspaceServices>("/workspace/services", "GET");
}

/** Switch a service on or off for the workspace; `warning` says what could not be revoked yet. */
export async function setWorkspaceService(
  service: string,
  enabled: boolean,
): Promise<{ warning: string | null }> {
  return jsonRequest(`/workspace/services/${service}`, "PUT", { enabled });
}

/** Drop the workspace's own setting, so its organization's default applies. */
export async function clearWorkspaceService(service: string): Promise<{ warning: string | null }> {
  return jsonRequest(`/workspace/services/${service}`, "DELETE");
}

/** What each level of a service offers, by its vendor's own tool labels. */
export type ToolLevels = { read: string[]; write: string[]; destructive?: string[]; never: string[] };

export async function fetchToolLevels(service: string): Promise<ToolLevels> {
  return jsonRequest<ToolLevels>(`/service-connections/${encodeURIComponent(service)}/tool-levels`, "GET");
}

export async function removeServiceGrant(
  agentId: string,
  service: string,
): Promise<{ warning: string | null }> {
  return jsonRequest(`/agents/${agentId}/service-grants/${service}`, "DELETE");
}

export interface GitHubRepository {
  id: number;
  name: string;
}

export interface GitHubInstallation {
  id: number;
  account: string;
  repositories: GitHubRepository[];
}

/** The signed-in person's GitHub connection, and the repositories the App lets them reach. */
/** The GitHub App a workspace signs in through: its organization's own, or
 * Switch's (the server's). */
export interface GitHubAppUsed {
  slug: string;
  url: string;
  source: "organization" | "server";
}

export type GitHubConnection =
  | { status: "not_connected"; install_url: string | null; app?: GitHubAppUsed | null }
  | {
      status: "connected";
      /** The App in use; null where none is (a pasted token only). */
      app?: GitHubAppUsed | null;
      /** `oauth` through the App; a pasted token reaches no installations. */
      method: "oauth" | "token" | "keys";
      login: string;
      /** Where the App is installed; null where this server has no App. */
      install_url: string | null;
      installations: GitHubInstallation[];
      /** Organizations whose single sign-on hides their installation from this sign-in. */
      sso_hidden_organizations: string[];
    };

export async function fetchGitHubConnection(): Promise<GitHubConnection> {
  return jsonRequest<GitHubConnection>("/provider-connections/github", "GET");
}

/**
 * Owner-only addressing: the owner alone, none of the owner's agents, as
 * Switch Console sends it. What the grant screens offer when others can
 * address an agent with grants: an agent the owner runs could pass on a
 * request someone else gave it.
 */
export const OWNER_ONLY_POLICY: AddressingPolicy = {
  rules: [
    {
      rooms: "*",
      room_groups: "*",
      users: [],
      agents: [],
      owner: true,
      owner_agents: false,
    },
  ],
};

// ── Decision routing ──────────────────────────────────────────────────────

/** A read whose route a server may not have: null for its 404. */
async function jsonOrAbsent<T>(path: string): Promise<T | null> {
  try {
    return await fetchJson<T>(path);
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return null;
    throw err;
  }
}

/** Where the workspace's Auto-route decisions come from, its admins only. Null
 * on a server without Auto-route, which has no such route. */
export async function fetchDecisionSettings(): Promise<DecisionSettings | null> {
  const json = await jsonOrAbsent<DecisionSettingsJson>("/decision-settings");
  return json === null ? null : decisionSettingsFromJson(json);
}

/** Save the workspace's decision settings. A refusal of the values (an own
 * endpoint where the server takes none, a model named, a bad URL) answers
 * `refused` with the server's reason and code; anything else throws. */
export async function updateDecisionSettings(input: DecisionSettingsInput): Promise<DecisionSaveResult> {
  const res = await gatewayFetch(`${BASE}/decision-settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(decisionSettingsBody(input)),
  });
  const payload = await res.json().catch(() => null);
  if (res.ok) return { kind: "saved", settings: decisionSettingsFromJson(payload as DecisionSettingsJson) };
  const refusal = res.status === 400 || res.status === 422 ? decisionRefusalFromBody(payload) : null;
  if (refusal !== null) return { kind: "refused", refusal };
  const detail = payload?.detail ?? null;
  throw new ApiError(res.status, detail, errorText(detail, `${res.status} ${res.statusText}`));
}

/** Run one sample decision against the endpoint as entered, or the server's model. */
export async function testDecisionSettings(input: DecisionTestInput): Promise<DecisionTestOutcome> {
  return decisionTestOutcomeFromJson(
    await jsonRequest<DecisionTestJson>("/decision-settings/test", "POST", decisionSettingsBody(input)),
  );
}

/** The routing every room of the workspace follows until it chooses its own,
 * its admins only. Null on a server that predates a workspace default. */
export async function fetchDefaultRouting(): Promise<DefaultRouting | null> {
  const json = await jsonOrAbsent<DefaultRoutingJson>("/decision-settings/default-routing");
  return json === null ? null : defaultRoutingFromJson(json);
}

/** Set the workspace's default routing, or null to follow the server's. */
export async function updateDefaultRouting(mode: DefaultRoutingMode | null): Promise<DefaultRouting> {
  return defaultRoutingFromJson(
    await jsonRequest<DefaultRoutingJson>("/decision-settings/default-routing", "PUT", { mode }),
  );
}

// ── Connector app credentials (the server's operator only) ───────────────

export type ConnectorAppKind = "github_app" | "oauth_client";
export type ConnectorAppField = "client_id" | "client_secret" | "private_key" | "choices";

/** Whether a secret is set, and how the operator recognises it; never the secret. */
export interface ConnectorAppSecret {
  set: boolean;
  /** A client secret's last four characters. */
  last4?: string | null;
  /** A private key's SHA-256 fingerprint, as GitHub lists it. */
  fingerprint?: string | null;
}

/** The app one connector signs in through, and where it comes from. */
export interface ConnectorApp {
  slug: string;
  name: string;
  kind: ConnectorAppKind;
  source: "configuration" | "saved" | "none";
  /** The variables that set it from configuration. */
  configuration_variables: string[];
  /** GitHub's HOSTED_GITHUB_CONFIG_PATH: no private key, so it can't be copied. */
  deprecated: boolean;
  client_id: string | null;
  /** The client saved here, when there is one. */
  saved_client_id: string | null;
  fields: { slug?: string | null };
  /**
   * What the app pins, for a vendor whose app is made in one account (its
   * host): each value asked for when the app is saved. Empty for most.
   */
  choice_fields?: ConnectorAppChoiceField[];
  /** The values saved for `choice_fields`. */
  choices?: Record<string, string>;
  secrets: Record<string, ConnectorAppSecret>;
  /** Saved here, but configuration is set, so Switch uses that. */
  saved_ignored: boolean;
  /** Saved here under a key the server no longer has. */
  unreadable: boolean;
  /** Why the app saved here can't be used. */
  load_error: string | null;
  /** Where the vendor sends people back to Switch; null without a GATEWAY_PUBLIC_URL it accepts. */
  redirect_uri: string | null;
  /** Every address to register at the vendor: Core's own callback, or one per port of Switch Console's listener. */
  redirect_uris: string[];
  /** Whether the vendor sends people back to the server, so it needs GATEWAY_PUBLIC_URL. */
  needs_public_url: boolean;
  /** The scopes a sign-in asks for, where the vendor's app must list them:
   * those of every connector that signs in through it. */
  scopes: string[];
  /** The other connectors, by name, that sign in through this app. Absent
   * from older servers. */
  serves?: string[];
  /** Why it can't be set up here, before any vendor is asked; null when nothing stops it. */
  setup_blocked: string | null;
  /**
   * A GitHub App short of the write permissions, as GitHub last answered:
   * agents can only read through it, and a write grant is refused.
   */
  read_only: boolean;
  /** The permissions it lacks to write, as the App's settings page names them. */
  lacks_write: string[];
  install_url: string | null;
  /** When the app saved here was first saved; null with none saved. */
  created_at: string | null;
  updated_by_name: string | null;
  updated_at: string | null;
  connected_members: number;
  workspaces: number;
  /** Agents' grants on the connections made through the app in use. */
  agent_grants: number;
  /** A GitHub App's: the GitHub accounts those grants name repositories on. Absent from older servers. */
  grant_accounts?: GrantAccount[];
  /** Connections made through an app this server no longer uses. */
  stale_connections: number;
  /** The server's page only: organizations that use an app of their own,
   * so this one doesn't apply in their workspaces. Absent from older servers. */
  organizations_with_own_app?: number;
  /** An organization's page only: whether the server has an app its
   * workspaces use while the organization saves none of its own. */
  server_app?: boolean;
}

/** One value an app pins, typed when it is saved and held to `pattern` (in full). */
export interface ConnectorAppChoiceField {
  name: string;
  label: string;
  help: string | null;
  pattern: string;
}

/** The server's connector apps; a service that needs no app of the operator's is not listed. */
export interface ConnectorApps {
  public_url: string | null;
  apps: ConnectorApp[];
}

export interface ConnectorAppCheck {
  name: string;
  ok: boolean;
  message: string;
  field: ConnectorAppField | null;
  /** What the check could not see, for the operator to confirm themselves. */
  note: string | null;
}

export interface SaveConnectorAppInput {
  client_id: string;
  client_secret?: string;
  private_key?: string;
  /** Switching to another app on purpose: everyone connected must reconnect. */
  replace: boolean;
  /** The values the app pins (`ConnectorApp.choice_fields`); left out, the saved ones stay. */
  choices?: Record<string, string>;
}

/** A GitHub account agents' grants name repositories on: how many, and in how many grants. */
export interface GrantAccount {
  account: string;
  repositories: number;
  grants: number;
}

export interface ConnectorAppImpact {
  connected_members: number;
  workspaces: number;
  agent_grants: number;
  /** A GitHub App's: where the new App must be installed for grants to move to it. Absent from older servers. */
  grant_accounts?: GrantAccount[];
}

/** A save the vendor refused: what it said, and the value to look at again. */
export class ConnectorAppRefusal extends ApiError {
  readonly field: ConnectorAppField | null;

  constructor(status: number, message: string, field: ConnectorAppField | null) {
    super(status, message, message);
    this.name = "ConnectorAppRefusal";
    this.field = field;
  }
}

/** Whose apps a page manages: the server's, its operator's alone, or the
 * current workspace's organization's, its org admins'. */
export type ConnectorAppScope = "server" | "organization";

const CONNECTOR_APPS_PATH: Record<ConnectorAppScope, string> = {
  server: "/connector-apps",
  organization: "/organizations/current/connector-apps",
};

export async function fetchConnectorApps(scope: ConnectorAppScope): Promise<ConnectorApps> {
  return jsonRequest<ConnectorApps>(CONNECTOR_APPS_PATH[scope], "GET");
}

/** A saved app, and what the vendor said when Switch checked it; none from an older server. */
export interface SavedConnectorApp {
  app: ConnectorApp;
  checks: ConnectorAppCheck[];
}

export async function saveConnectorApp(
  scope: ConnectorAppScope,
  service: string,
  input: SaveConnectorAppInput,
): Promise<SavedConnectorApp> {
  const res = await gatewayFetch(`${BASE}${CONNECTOR_APPS_PATH[scope]}/${service}`, {
    method: "PUT",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  const payload = await res.json().catch(() => null);
  if (!res.ok) {
    const detail = payload?.detail ?? null;
    const message = errorText(detail, `${res.status} ${res.statusText}`);
    if (res.status === 422 && payload && "checks" in payload) {
      throw new ConnectorAppRefusal(res.status, message, payload.field ?? null);
    }
    throw new ApiError(res.status, detail, message);
  }
  const { checks, ...app } = payload as ConnectorApp & { checks?: ConnectorAppCheck[] };
  return { app, checks: checks ?? [] };
}

export async function importConnectorApp(service: string): Promise<ConnectorApp> {
  return jsonRequest<ConnectorApp>(`/connector-apps/${service}/import`, "POST");
}

export async function checkConnectorApp(
  scope: ConnectorAppScope,
  service: string,
): Promise<{ ok: boolean; checks: ConnectorAppCheck[] }> {
  return jsonRequest(`${CONNECTOR_APPS_PATH[scope]}/${service}/check`, "POST");
}

/** GitHub's new-App form and the manifest to post to it (`POST …/manifest`). */
export interface GitHubAppManifestForm {
  action: string;
  manifest: Record<string, unknown>;
}

export async function startGitHubAppManifest(
  scope: ConnectorAppScope,
  service: string,
  input: { redirect_url: string; organization: string | null; only_owner: boolean; name_tag: string },
): Promise<GitHubAppManifestForm> {
  return jsonRequest<GitHubAppManifestForm>(
    `${CONNECTOR_APPS_PATH[scope]}/${service}/manifest`,
    "POST",
    input,
  );
}

/** The App GitHub made from Switch's manifest, as GitHub names it. */
export interface CreatedGitHubApp {
  name: string;
  owner: string;
  html_url: string;
}

export async function convertGitHubAppManifest(
  scope: ConnectorAppScope,
  service: string,
  code: string,
): Promise<{ app: ConnectorApp; checks: ConnectorAppCheck[]; created: CreatedGitHubApp }> {
  const { checks, created, ...app } = await jsonRequest<
    ConnectorApp & { checks: ConnectorAppCheck[]; created: CreatedGitHubApp }
  >(`${CONNECTOR_APPS_PATH[scope]}/${service}/manifest/conversion`, "POST", {
    code,
    replace: false,
  });
  return { app, checks, created };
}

export async function fetchConnectorAppImpact(
  scope: ConnectorAppScope,
  service: string,
  clientId: string,
  newPins: boolean,
): Promise<ConnectorAppImpact> {
  const params = new URLSearchParams({ client_id: clientId, new_pins: String(newPins) });
  return jsonRequest<ConnectorAppImpact>(
    `${CONNECTOR_APPS_PATH[scope]}/${service}/impact?${params}`,
    "GET",
  );
}

export async function removeConnectorApp(
  scope: ConnectorAppScope,
  service: string,
): Promise<ConnectorAppImpact> {
  return jsonRequest<ConnectorAppImpact>(`${CONNECTOR_APPS_PATH[scope]}/${service}`, "DELETE");
}

// ── Who uses a connector, from its page ──────────────────────────────────

/** One of the signed-in person's own agents, and its grant on a connector. */
export interface ServiceAgent {
  agent_id: string;
  name: string;
  granted: boolean;
  grant: ServiceGrant | null;
  /** Whether Switch Console runs it, so it can be granted a connector at all. */
  grantable: boolean;
  /** Others can address it, so they could have it act as its owner. */
  addressing_open: boolean;
}

export async function fetchServiceAgents(service: string): Promise<ServiceAgent[]> {
  return jsonRequest<ServiceAgent[]>(`/service-connections/${service}/agents`, "GET");
}

/** Someone connected to a connector in this workspace, as its admins see them. */
export interface ConnectedPerson {
  user_id: string;
  name: string;
  status: Exclude<ServiceConnection["status"], "not_connected">;
  connected_at: string;
  /** How many of their agents are granted it. */
  agents: number;
  /** Someone else's: an admin's own is disconnected, not revoked. */
  can_revoke: boolean;
}

/** An agent granted a connector in this workspace, whoever owns it. */
export interface GrantedAgent {
  agent_id: string;
  name: string;
  owner_id: string;
  owner_name: string;
  grant: ServiceGrant;
  /** Others than its owner can address it, and so have it act as its owner. */
  addressing_open: boolean;
}

export interface ServiceInWorkspace {
  people: ConnectedPerson[];
  agents: GrantedAgent[];
}

/** Who uses a connector in this workspace: its admins only. */
export async function fetchServiceInWorkspace(service: string): Promise<ServiceInWorkspace> {
  return jsonRequest<ServiceInWorkspace>(`/service-connections/${service}/workspace`, "GET");
}

/** End someone else's connection, as a workspace admin. */
export async function revokeServiceConnection(
  service: string,
  userId: string,
): Promise<{ warning: string | null }> {
  return jsonRequest(`/service-connections/${service}/people/${userId}`, "DELETE");
}

/** End your own connection; `warning` names what could not be revoked. */
export async function disconnectService(service: string): Promise<{ warning: string | null }> {
  return jsonRequest(`/service-connections/${service}`, "DELETE");
}

/** Where a sign-in started here sends the browser, and the id the
 * connector's page reads its outcome by when the browser comes back. GitHub
 * signs in through its own App, so its flows have their own routes. */
function signInFlows(service: string): string {
  return service === "github" ? "/provider-connections/github/flows" : `/service-connections/${service}/flows`;
}

/** What starts a sign-in: the choices, and the level where the person
 * picked one. An older server takes no level, so none is sent unpicked. */
function signInBody(choices: Record<string, string>, level: ConnectLevel | null): Record<string, unknown> {
  return level === null ? { choices } : { choices, level };
}

/** Start a sign-in here with what the person picked for the service's
 * choices (a site), or none where it asks nothing, at `level`, or the
 * highest the service offers where null. */
export async function startWebSignIn(
  service: string,
  choices: Record<string, string>,
  level: ConnectLevel | null,
): Promise<{ id: string; url: string }> {
  return jsonRequest(`${signInFlows(service)}/web`, "POST", signInBody(choices, level));
}

/** Begin a manual-step sign-in: the vendor's page to open, which comes back
 * to an address on this computer that the person pastes back. */
export async function startManualSignIn(
  service: string,
  choices: Record<string, string>,
  level: ConnectLevel | null,
): Promise<{ id: string; url: string }> {
  return jsonRequest(`${signInFlows(service)}/paste`, "POST", signInBody(choices, level));
}

/** Finish a manual-step sign-in with the address the browser landed on. */
export async function finishManualSignIn(service: string, id: string, address: string): Promise<unknown> {
  return jsonRequest(`${signInFlows(service)}/${encodeURIComponent(id)}/paste`, "POST", { address });
}

/** How a sign-in ended, as the connector's page reads it on the way back:
 * `pending` while it never got back from the vendor. */
export interface SignInOutcome {
  status: "pending" | "checking" | "connected" | "failed";
  account: string | null;
  error: string | null;
  warning: string | null;
}

export async function fetchSignInOutcome(service: string, id: string): Promise<SignInOutcome> {
  const answer = await jsonRequest<SignInOutcome & { login?: string }>(`${signInFlows(service)}/${id}`, "GET");
  return {
    status: answer.status,
    account: answer.account ?? (answer.login || null),
    error: answer.error,
    warning: answer.warning,
  };
}

/** Done with a sign-in's outcome: it is dropped rather than left to expire. */
export async function dropSignIn(service: string, id: string): Promise<void> {
  return noContentRequest(`${signInFlows(service)}/${id}`, "DELETE");
}

/** Connect a service by pasting a token or keys in place of signing in, at
 * the site picked, once its vendor accepts them; pasting again replaces them. */
export async function connectServiceWithPaste(
  service: string,
  paste: { method: ServicePasteMethod["method"]; fields: Record<string, string>; choices: Record<string, string> },
): Promise<{ warning: string | null; external_identity: string }> {
  return jsonRequest(`/service-connections/${service}/paste`, "PUT", paste);
}

/** Connect a key-based connector, or replace its key, once the vendor accepts it. */
export async function connectServiceWithKey(
  service: string,
  fields: Record<string, string>,
): Promise<{ warning: string | null; external_identity: string }> {
  return jsonRequest(`/service-connections/${service}/key`, "PUT", { fields });
}

// ── Custom connectors: a remote MCP server someone adds by its address ────

export async function inspectCustomConnector(url: string): Promise<CustomInspection> {
  return jsonRequest("/custom-connectors/inspect", "POST", { url });
}

/** A key or no credentials: its tools. A sign-in: whether it can start (`sign_in_ready`). */
export async function testCustomConnector(
  auth: CustomConnectorAuth,
): Promise<CustomTestResult> {
  return jsonRequest("/custom-connectors/test", "POST", auth);
}

/** A custom connector's server's own icon, fetched by Switch (never a third party), as a `data:` URL. */
export async function fetchCustomConnectorIcon(url: string): Promise<{ icon_data_url: string | null }> {
  return jsonRequest("/custom-connectors/icon", "POST", { url });
}

/** Add one; with a key or no credentials the person adding it is connected. The new entry, as listed. */
export async function createCustomConnector(connector: NewCustomConnector): Promise<ServiceConnection> {
  return jsonRequest("/custom-connectors", "POST", connector);
}

export async function updateCustomConnector(slug: string, edit: CustomConnectorEdit): Promise<ServiceConnection> {
  return jsonRequest(`/custom-connectors/${encodeURIComponent(slug)}`, "PATCH", edit);
}

/** Remove it: every person's connection and every agent's grant on it go too.
 * `warnings` says what Switch could not revoke at the server. */
export async function removeCustomConnector(slug: string): Promise<{ warnings: string[] }> {
  return jsonRequest(`/custom-connectors/${encodeURIComponent(slug)}`, "DELETE");
}

/** Its tools, listed live with the person's own connection. */
export async function fetchCustomConnectorTools(slug: string): Promise<CustomTool[]> {
  return (await jsonRequest<{ tools: CustomTool[] }>(`/custom-connectors/${encodeURIComponent(slug)}/tools`, "GET"))
    .tools;
}

/** Connect one that takes no credentials. */
export async function connectCustomConnector(slug: string): Promise<void> {
  return noContentRequest(`/custom-connectors/${encodeURIComponent(slug)}/connect`, "POST");
}

// ── Agent secrets: a person's own, sealed in the browser to one machine ───

/** The person's own secrets with their grants, never a value; null when the server keeps none (a 404). */
export async function fetchAgentSecrets(): Promise<AgentSecret[] | null> {
  try {
    return (await jsonRequest<{ secrets: AgentSecret[] }>("/agent-secrets", "GET")).secrets;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** The newest deliveries of the person's secrets into agent sessions, newest first. */
export async function fetchAgentSecretDeliveries(): Promise<AgentSecretDelivery[]> {
  return (await jsonRequest<{ deliveries: AgentSecretDelivery[] }>("/agent-secrets/deliveries?limit=200", "GET"))
    .deliveries;
}

/** What the person's agents asked for, waiting for an answer; null when the server takes no requests (a 404). */
export async function fetchAgentSecretRequests(): Promise<AgentSecretRequest[] | null> {
  try {
    return (await jsonRequest<{ requests: AgentSecretRequest[] }>("/agent-secrets/requests", "GET")).requests;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** Declines what one of the person's agents asked for; Switch tells the agent. */
export async function declineAgentSecretRequest(requestId: string): Promise<{ agent_told: boolean }> {
  return jsonRequest(`/agent-secrets/requests/${encodeURIComponent(requestId)}/decline`, "POST");
}

/** Names a new secret; its value goes with each grant, sealed. */
export async function createAgentSecret(secret: {
  name: string;
  note: string;
  expires_at: string | null;
}): Promise<AgentSecret> {
  return (await jsonRequest<{ secret: AgentSecret }>("/agent-secrets", "POST", secret)).secret;
}

/** Gives a secret to an agent, sealed to its machine's key for `scope`; replaces any grant of it the agent has. */
export async function putAgentSecretGrant(
  secretId: string,
  agentId: string,
  grant: { delivery: SecretDelivery; scope: SecretScope; sealed: SealedLogin },
): Promise<{ grant: AgentSecretGrant; answered_request?: { request_id: string; agent_told: boolean } | null }> {
  return jsonRequest(
    `/agent-secrets/${encodeURIComponent(secretId)}/grants/${encodeURIComponent(agentId)}`,
    "PUT",
    grant,
  );
}

/** Takes a secret back from an agent. */
export async function deleteAgentSecretGrant(secretId: string, agentId: string): Promise<void> {
  await jsonRequest(`/agent-secrets/${encodeURIComponent(secretId)}/grants/${encodeURIComponent(agentId)}`, "DELETE");
}

export async function setAgentSecretNote(secretId: string, note: string): Promise<void> {
  await jsonRequest(`/agent-secrets/${encodeURIComponent(secretId)}/note`, "PUT", { note });
}

/** Changes when a secret expires, which revokes every grant of it: each sealed the old expiry. */
export async function setAgentSecretExpiry(secretId: string, expiresAt: string | null): Promise<SecretExpiryChange> {
  const { revoked_grants, message } = await jsonRequest<SecretExpiryChange>(
    `/agent-secrets/${encodeURIComponent(secretId)}/expiry`,
    "PUT",
    { expires_at: expiresAt },
  );
  return { revoked_grants, message };
}

/** Deletes a secret and every grant of it. */
export async function deleteAgentSecret(secretId: string): Promise<void> {
  await jsonRequest(`/agent-secrets/${encodeURIComponent(secretId)}`, "DELETE");
}
