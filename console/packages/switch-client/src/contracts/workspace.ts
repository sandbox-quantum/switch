/** Workspaces and organizations as their settings pages read them: members, roles, invitations, workspaces, data retention, erasing a person, usage and budgets, routing defaults, API keys and guardrails. */

import { refusalOf } from '../model/refusals';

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

export interface CreateApiKeyResult {
  id: string;
  label: string;
  key: string;
  created_at: string;
  expires_at: string | null;
}

/** Days until a new key stops working, or `"never"`. The server allows 1–365. */
export type ApiKeyLifetime = number | 'never';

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

// ── Session and workspaces ──────────────────────────────────────────────────
export type TenantRole = 'admin' | 'member';

export type OrganizationRole = 'org_admin' | 'member';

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

export type OwnershipKind =
  | 'agent'
  | 'room'
  | 'package'
  | 'reference'
  | 'reference_type'
  | 'document'
  | 'template';

export interface OwnershipTransferResult {
  kind: OwnershipKind;
  id: string;
  owner_id: string;
  // An agent's API key is re-issued to its new owner, who has to reconnect it.
  agent_key_reissued: boolean;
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
  handed_over: Partial<Record<Exclude<OwnershipKind, 'agent'>, number>>;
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

export interface WorkspaceArchiveState {
  id: string;
  name: string;
  archived_at: string | null;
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
  handed_over: MemberRemovalResult['handed_over'];
  /** Rooms they started as chats, which stay with the people in them. */
  rooms_kept: number;
}

/** How many of each a removal asked to delete what the person owns deleted. */
export interface DeletedBelongings {
  agents: number;
  machines: number;
  cloud_boxes: number;
}

/** What an organization set for a service across its workspaces: on or off,
 * and whether workspace admins may change it. */
export interface OrganizationServiceSetting {
  enabled: boolean;
  locked: boolean;
}

export interface OrganizationServices {
  /** How many workspaces the organization has. */
  workspaces: number;
  services: OrganizationService[];
}

/** An organization member as its Users page lists them: with the
 * organization's workspaces they hold a membership in. An org admin in none
 * is in the organization as a whole. */
export interface OrganizationMemberEntry extends OrganizationMember {
  workspaces: OrganizationMemberWorkspace[];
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

/** Something in the organization that needs an admin's attention now. Read
 * from how things stand, so it is gone once fixed. */
export interface OrganizationIssue {
  kind: OrganizationIssueKind;
  // Null for an issue of the organization's own.
  workspace_id: string | null;
  workspace_name: string | null;
  agents: string[];
}

export const ORGANIZATION_AUDIT_PAGE = 50;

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
  unanswered: { room_id: string; reason: 'bridge_not_connected' | 'could_not_tell' }[];
  // Set when the batch stopped early.
  stopped: 'rate_limited' | 'timed_out' | null;
  // Listed rooms still to ask about: no recorded type, not already found
  // unplaceable.
  remaining: number;
}

/** The most rooms one apply changes; the server refuses more. */
export const MAKE_PRIVATE_MAX = 200;

/** `identity`: someone on a connected app, `id` is their platform identity.
 * `former`: someone on an app since disconnected, `id` is the sender id their
 * messages carry, and `bridge_name` is null. `member`: someone taking part
 * from Switch Console, `id` is their member client, `platform` is `switch` and
 * `bridge_name` is null; a deleted account's is named "Former member". */
export interface Person {
  id: string;
  kind: 'identity' | 'former' | 'member';
  username: string;
  platform: string;
  bridge_name: string | null;
  message_count: number;
  claimed_by: PersonClaimant[];
}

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

export interface EcosystemGraphData {
  nodes: EcosystemNode[];
  edges: EcosystemEdge[];
  // Reflects the server flag. When false, owner data is withheld.
  show_owners: boolean;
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
  // Whether Apps is enabled for this workspace (per-org/workspace rollout gate).
  apps_enabled?: boolean;
  // Whether Apps carries the Beta label on this server.
  apps_beta?: boolean;
}

export interface UsageTotal {
  metric: UsageMetric;
  client_id: string;
  // Null when the client has since been deleted; its spend still counts.
  client_name: string | null;
  client_type: string | null;
  model: string;
  amount: number;
}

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

export interface SessionUser {
  id: string;
  name: string;
  email: string;
  is_operator: boolean;
}

export type SessionStateName = 'ready' | 'needs_selection' | 'needs_workspace';

/** Who receives what a removed member owns in the workspace: the admin
 * removing them when that admin is a member, otherwise its longest-standing
 * other admin. */
export interface RemovalHeir {
  user_id: string;
  name: string;
  email: string;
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

// Mirrors `OrganizationIssueKind` in core/switch_core/db/audit.py, by hand.
export type OrganizationIssueKind =
  | 'no_org_admin'
  | 'workspace_without_admin'
  | 'agents_without_acting_owner'
  | 'directory_organization_deleted';

export type EmailDelivery = 'sent' | 'not_configured' | 'failed' | 'not_requested';

// ── Public rooms on private channels ──────────────────────────────────────
/** Why a listed room starts unticked. */
export type PrivateChannelRoomCaution =
  | 'members_not_listed'
  | 'channel_type_not_recorded'
  | 'channel_type_unknown'
  | 'many_people'
  | 'bridge_not_connected';

// ── Erasing a person ───────────────────────────────────────────────────────
export interface PersonClaimant {
  user_id: string;
  name: string;
}

export type ErasureState = 'queued' | 'running' | 'done' | 'failed';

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

export type UsageMetric =
  | 'messages'
  | 'turns'
  | 'input_tokens'
  | 'output_tokens'
  | 'cache_read_tokens'
  | 'cache_write_tokens';

// ── Ecosystem graph ──────────────────────────────────────────────────────────
export type EcosystemNodeKind = 'switch' | 'agent_type' | 'agent' | 'bridge';

/** What the person owns, when `err` is a removal refused because they own
 * agents; null for any other failure. */
export function ownedRefusal(err: unknown): OwnedBelongings | null {
  const refused = refusalOf(err);
  if (refused === null || refused.status !== 409) return null;
  const detail = refused.detail;
  if (detail === null || typeof detail !== 'object') return null;
  const record = detail as Record<string, unknown>;
  if (record.error !== 'owns_agents' || record.owned === null || typeof record.owned !== 'object') {
    return null;
  }
  return record.owned as OwnedBelongings;
}

/** A key that no longer authenticates, kept for a person to see and remove. */
export const RETIRED_KEY_TYPE = 'retired';

/** The longest name the server takes for a workspace. */
export const WORKSPACE_NAME_MAX = 255;

/** The longest organization name the server takes. */
export const ORGANIZATION_NAME_MAX = 255;

// ── Data retention ─────────────────────────────────────────────────────────
export const MAX_MESSAGE_RETENTION_DAYS = 3650;

export const USAGE_METRICS: UsageMetric[] = [
  'messages',
  'turns',
  'input_tokens',
  'output_tokens',
  'cache_read_tokens',
  'cache_write_tokens',
];

// Messages and turns are not counted per model, so a budget on them covers
// every model and the server refuses one that names a model.
export const PER_MODEL_METRICS: UsageMetric[] = [
  'input_tokens',
  'output_tokens',
  'cache_read_tokens',
  'cache_write_tokens',
];

// The server's bounds on a budget: at most a leap year, and at most the largest
// integer a JavaScript number holds exactly.
export const MAX_BUDGET_PERIOD_HOURS = 8784;

export const MAX_BUDGET_AMOUNT = Number.MAX_SAFE_INTEGER;
