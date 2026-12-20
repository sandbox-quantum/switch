/** The signed-in person's account and session as the dashboard reads them: signing in and up, the session and its workspaces, invitations to them, the license and team survey, and closing the account. */

import { refusalOf } from '../model/refusals';
import type {
  DeletedBelongings,
  OrganizationRole,
  OwnedBelongings,
  TenantMembership,
  TenantRole,
} from './workspace';

// ── Auth ────────────────────────────────────────────────────────────────────
export interface UserInfo {
  id: string;
  name: string;
  email: string;
  role: string;
  created_at: string;
}

/** What signing out answers. `endSessionUrl` is set when the session stood on
 * a WorkOS AuthKit session: the browser goes there for WorkOS to end that too,
 * and comes back to sign-in. `notice` says what could not be ended. */
export interface SignedOut {
  endSessionUrl: string | null;
  notice: string | null;
}

export interface SignOutAnswer {
  end_session_url?: string | null;
  detail?: unknown;
}

/** The signed-in account, as Your account shows it. */
export interface Me extends UserInfo {
  // False for an account made through single sign-on, which has no password
  // of its own to change.
  has_password: boolean;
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

export interface StartOverAnswer {
  finished?: boolean;
  waiting?: unknown;
  end_session_url?: string | null;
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
  deployment_kind?: 'switch_cloud' | 'managed_by_console' | 'self_hosted';
}

export interface OrganizationSummary {
  id: string;
  slug: string;
  name: string;
  role: OrganizationRole;
}

export interface WorkspaceCounts {
  id: string;
  users: number;
  agents: number;
}

/** An organization you're still a member of, though in none of its
 * workspaces: someone removed from their last one is left in it. */
export interface OrganizationWithoutWorkspace {
  id: string;
  name: string;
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

/** What leaving did: `warning` names sign-ins Switch couldn't revoke at a
 * vendor, `deleted` counts what `deleteOwned` deleted. */
export interface LeaveResult {
  ok: true;
  warning: string | null;
  deleted: DeletedBelongings | null;
}

/** `already_member`: they were in the workspace already at the invitation's
 * role or above, so nothing changed and the invitation wasn't spent. */
export interface InvitationAcceptResult extends TenantMembership {
  already_member: boolean;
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

/** What an invitation is to, and nothing else. */
export interface InvitationPreview {
  workspace_name: string;
  organization_name: string | null;
  role: TenantRole;
  /** An organization invite link: they join the organization, and the
   * workspace is only where they land in it. */
  joins_organization: boolean;
}

/** `sent`: a link was mailed now. `already_sent`: one went out moments ago,
 * so none was. Either way another may be asked for in `retry_after_seconds`. */
export interface EmailConfirmationRequested {
  status: 'sent' | 'already_sent';
  email: string;
  retry_after_seconds: number;
}

/** `already_confirmed`: the address was confirmed before this link. */
export interface EmailConfirmed {
  email: string;
  already_confirmed: boolean;
}

/** What deleting the account (or, with `reset`, resetting the test
 * account) would be refused with now, saying what to do first, or null when
 * it would go ahead. A reset tears down the cloud machine itself, so that
 * blocks only a deletion. */
/** What deleting (or resetting) the account would do now: the refusal it
 * would answer, or null; the Switch Cloud it removes with it (`box`, a v1
 * `cloud_machine`, or null for none); and whether a copy kept from before a
 * move to a box still exists, which goes too. */
export type CloudKind = 'box' | 'cloud_machine' | null;

export type SignupMode = 'default_tenant' | 'invite_only' | 'open';

/** One of the sign-in buttons configured for the identity provider: `id`
 * goes back to `/auth/oidc/login` to start that way of signing in. */
export interface OidcLoginOption {
  id: string;
  label: string;
}

/** One of the organization's workspaces the person leaves with it, and who
 * receives what they own there; null when nobody would. */
export interface LeaveWorkspace {
  id: string;
  name: string;
  handed_over_to: LeaveHeir | null;
}

/** Who receives what the person owns in a workspace they leave with the
 * organization. */
export interface LeaveHeir {
  id: string;
  name: string;
  email: string;
}

/** The server's answer when a change to a linked organization's members
 * waits on the admin signing in again. */
export function needsOrganizationSignIn(err: unknown): boolean {
  const detail = refusalOf(err)?.detail;
  return (
    !!detail &&
    typeof detail === 'object' &&
    (detail as Record<string, unknown>).error === 'directory_sign_in_required'
  );
}

/** Whether the server refused because the account hasn't confirmed its email
 * address, which accepting an invitation sent to it and joining a workspace
 * by its domain need. */
export function emailUnverified(err: unknown): boolean {
  const detail = refusalOf(err)?.detail;
  return (
    !!detail &&
    typeof detail === 'object' &&
    (detail as Record<string, unknown>).error === 'email_unverified'
  );
}

/** "We sent a link to X; you can send another in N minutes", for a link that
 * went out moments ago. */
export function alreadySentText(requested: EmailConfirmationRequested): string {
  const minutes = Math.max(1, Math.ceil(requested.retry_after_seconds / 60));
  return `We sent a link to ${requested.email}; you can send another in ${minutes} minute${minutes === 1 ? '' : 's'}.`;
}

/** One feature flag as the server sends it. */
export interface FeatureFlagState {
  key: string;
  enabled: boolean;
}
