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
import type { DefaultRoutingMode } from "@switch-console/switch-client/contracts/room-settings";
import { type FeatureFlagState, type FeatureFlags, featureFlagsFrom } from "./featureFlags";
import { ApiError, GATEWAY_BASE as BASE, errorText, failure } from "./gatewayCall";
import { LONG_REQUEST_TIMEOUT_MS, gatewayFetch } from "./gatewayFetch";
import { inChunks } from "./inBatches";
import { learnTelemetryEnabled } from "../telemetry/report";
import { signUpReferral } from "../telemetry/referral";


async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await gatewayFetch(`${BASE}${path}`, init);
  if (!res.ok) throw await failure(res);
  return (await res.json()) as T;
}

// ── Types ────────────────────────────────────────────────────────────────────

export interface BridgeInstallLink {
  key: string;
  label: string;
  description: string;
  url: string;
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

