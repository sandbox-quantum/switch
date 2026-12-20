import {
  type UserInfo,
  type SignedOut,
  type SignOutAnswer,
  type Me,
  type SupportRequestInput,
  type SupportRequestSent,
  type AccountDeletionCheck,
  type OwnOrganization,
  type StartOverProgress,
  type StartOverAnswer,
  type BrowserHandoffPeek,
  type AuthConfig,
  type OrganizationSummary,
  type WorkspaceCounts,
  type OrganizationWithoutWorkspace,
  type LeavePreview,
  type LeaveResult,
  type InvitationAcceptResult,
  type AddressedInvitation,
  type InvitationPreview,
  type EmailConfirmationRequested,
  type EmailConfirmed,
  type FeatureFlagState,
} from '../contracts/account';
import type {
  LicenseAcceptance,
  LicenseText,
  TeamSurvey,
  TeamSurveyAnswers,
} from '../contracts/onboarding';
import { type TenantMembership, type Session } from '../contracts/workspace';
import { refusalOf } from '../model/refusals';
import type { ChatsClientDeps, ChatsRequest } from './chats-client';

function signedOut(answer: SignOutAnswer, notice: string | null): SignedOut {
  return { endSessionUrl: answer.end_session_url ?? null, notice };
}

function startOverProgress(body: StartOverAnswer): StartOverProgress {
  if (body.finished === false) {
    return {
      finished: false,
      waiting: typeof body.waiting === 'string' ? body.waiting : null,
      endSessionUrl: null,
    };
  }
  return { finished: true, waiting: null, endSessionUrl: body.end_session_url ?? null };
}

/** The signed-in person: signing in, up and out, the session and switching workspace, their invitations, email confirmation, the license and team survey, support requests, and leaving or deleting their account. */
export class AccountClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(path: string, request: ChatsRequest = {}): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  async login(email: string, password: string): Promise<UserInfo> {
    return this.json<UserInfo>('/auth/login', { method: 'POST', body: { email, password } });
  }

  /** Creates an account and signs it in, where the server offers sign-up. */
  async signUp(
    input: { email: string; password: string; display_name: string | null },
    /** Where the link that brought the person came from, if the app knows. */
    referral: string | null
  ): Promise<UserInfo> {
    return this.json<UserInfo>('/auth/signup', {
      method: 'POST',
      body: input,
      // A header, not a body field: the body is strict, and an older server
      // ignores a header it does not know.
      ...(referral === null ? {} : { headers: { 'X-Switch-Referral': referral } }),
    });
  }

  // Throws when the cookie wasn't cleared, so a failed sign-out never looks
  // like a signed-out browser that a reload would sign straight back in.
  async logout(): Promise<SignedOut> {
    return signedOut(await this.json<SignOutAnswer>('/auth/logout', { method: 'POST' }), null);
  }

  async me(): Promise<Me> {
    return this.json<Me>('/auth/me');
  }

  async teamSurvey(): Promise<TeamSurvey> {
    return this.json<TeamSurvey>('/auth/me/team-survey');
  }

  async answerTeamSurvey(answers: TeamSurveyAnswers): Promise<TeamSurvey> {
    return this.json<TeamSurvey>('/auth/me/team-survey', { method: 'PUT', body: answers });
  }

  /** E-mails Switch support, replying to the signed-in person. The server
   * limits how many each person and workspace may send (429, with when to try
   * again), and answers 503 when it cannot send e-mail at all. */
  async sendSupportRequest(input: SupportRequestInput): Promise<SupportRequestSent> {
    return this.json<SupportRequestSent>('/support/requests', { method: 'POST', body: input });
  }

  async license(): Promise<LicenseText> {
    return this.json<LicenseText>('/license');
  }

  async licenseAcceptance(): Promise<LicenseAcceptance> {
    return this.json<LicenseAcceptance>('/auth/me/license');
  }

  async acceptLicense(version: string): Promise<LicenseAcceptance> {
    return this.json<LicenseAcceptance>('/auth/me/license', { method: 'PUT', body: { version } });
  }

  /** Records on the server that the Free Beta notice has been shown to the
   * caller, so neither the dashboard nor Switch Console shows it again by
   * itself. Asking again changes nothing. */
  async markFreeBetaSeen(): Promise<{ free_beta_seen: boolean }> {
    return this.json<{ free_beta_seen: boolean }>('/auth/me/free-beta-seen', { method: 'PUT' });
  }

  async changeMyName(name: string): Promise<Me> {
    return this.json<Me>('/auth/me', { method: 'PATCH', body: { name } });
  }

  async accountDeletionCheck(mode: 'delete' | 'reset'): Promise<AccountDeletionCheck> {
    const path = mode === 'reset' ? '/auth/me/deletion?mode=reset' : '/auth/me/deletion';
    const check = await this.json<{
      refusal: string | null;
      machine?: string | null;
      machines?: number;
      moved_recently?: boolean;
      organizations?: OwnOrganization[];
      refusal_with_organizations?: string | null;
    }>(path);
    return {
      refusal: check.refusal,
      cloud: check.machine === 'box' || check.machine === 'cloud_machine' ? check.machine : null,
      cloudCount: typeof check.machines === 'number' ? check.machines : 0,
      movedRecently: check.moved_recently === true,
      organizations: Array.isArray(check.organizations) ? check.organizations : [],
      refusalWithOrganizations: check.refusal_with_organizations ?? null,
    };
  }

  /** Deletes the account everywhere, confirmed by its email typed out. While
   * the account's Switch Cloud is still being removed it answers `finished:
   * false` with what it waits on, having deleted nothing yet: asking again
   * carries on, and the account goes only once its cloud machine has. */
  async deleteMyAccount(email: string, deleteOrganizations: boolean): Promise<StartOverProgress> {
    const res = await this.deps.call(`/auth/me?progress=1`, {
      method: 'DELETE',
      body: { email, delete_organizations: deleteOrganizations },
      slow: true,
    });
    return startOverProgress((await res.json().catch(() => ({}))) as StartOverAnswer);
  }

  /** Wipes a test account and everything it owns, on a test server that allows it, confirmed by its email.
   * While a cloud machine is still being torn down it says what it waits on; a server older than that
   * answer finished whenever it answered. */
  async resetTestAccount(email: string): Promise<StartOverProgress> {
    const res = await this.deps.call(`/auth/me/reset-test-account`, {
      method: 'POST',
      body: { email },
      slow: true,
    });
    return startOverProgress((await res.json().catch(() => ({}))) as StartOverAnswer);
  }

  async startOverTestAccount(email: string): Promise<StartOverProgress> {
    const res = await this.deps.call(`/auth/me/start-over`, {
      method: 'POST',
      body: { email },
      slow: true,
    });
    return startOverProgress((await res.json()) as StartOverAnswer);
  }

  // The code goes in the body, never in an address, so no log or Referer holds it.
  async peekBrowserHandoff(code: string): Promise<BrowserHandoffPeek> {
    return this.json<BrowserHandoffPeek>('/auth/handoff/peek', { method: 'POST', body: { code } });
  }

  /** Spends the link and signs this browser in; `next` is the page to open. */
  async redeemBrowserHandoff(code: string): Promise<{ next: string }> {
    return this.json<{ next: string }>('/auth/handoff/redeem', { method: 'POST', body: { code } });
  }

  /** The signed-in session, or null when nobody is signed in. Any other
   * failure throws: a server error is not the same answer as "signed out". */
  async session(): Promise<Session | null> {
    try {
      return await this.json<Session>('/auth/session');
    } catch (err) {
      if (refusalOf(err)?.status === 401) return null;
      throw err;
    }
  }

  /** Create an organization with a first workspace of the same name, and switch
   * the session into the workspace. */
  async createTenant(name: string): Promise<TenantMembership> {
    // Creating it in the account every Switch product shares can take the
    // server up to 90 seconds, past the usual request timeout: giving up sooner
    // shows a failure for an organization that is still being made, and trying
    // again finds it made.
    const created = await this.json<{ workspace: TenantMembership }>('/organizations', {
      method: 'POST',
      body: { name },
      slow: true,
    });
    return created.workspace;
  }

  /** The organizations of the workspaces the caller may enter. */
  async organizations(): Promise<OrganizationSummary[]> {
    return this.json<OrganizationSummary[]>('/organizations');
  }

  /** How many people and agents each workspace the caller may enter has. */
  async workspaceCounts(): Promise<WorkspaceCounts[]> {
    return this.json<WorkspaceCounts[]>('/tenants/counts');
  }

  async switchTenant(tenantId: string): Promise<void> {
    await this.json(`/tenants/${encodeURIComponent(tenantId)}/switch`, { method: 'POST' });
  }

  async myInvitations(): Promise<AddressedInvitation[]> {
    return this.json<AddressedInvitation[]>('/invitations/mine');
  }

  /** Accepts it by id, their email standing in for the token, and switches the
   * session into its workspace. */
  async acceptMyInvitation(invitation: AddressedInvitation): Promise<InvitationAcceptResult> {
    return this.json<InvitationAcceptResult>('/invitations/mine/accept', {
      method: 'POST',
      body: {
        tenant_id: invitation.tenant_id,
        invitation_id: invitation.id,
      },
    });
  }

  /** Refused exactly as accepting it now would be; changes nothing. */
  async previewInvitation(token: string): Promise<InvitationPreview> {
    return this.json<InvitationPreview>('/invitations/preview', {
      method: 'POST',
      body: { token },
    });
  }

  async acceptInvitation(token: string): Promise<InvitationAcceptResult> {
    return this.json<InvitationAcceptResult>('/invitations/accept', {
      method: 'POST',
      body: { token },
    });
  }

  /** Mails the signed-in account a link confirming its address. A limit on
   * links refuses with 429 whose `error` is `daily_limit`,
   * `too_many_unanswered` or `server_limit`, and whose message says what to do. */
  async requestEmailConfirmation(): Promise<EmailConfirmationRequested> {
    return this.json<EmailConfirmationRequested>('/auth/email/confirmation', { method: 'POST' });
  }

  /** Confirms the signed-in account's address with the link mailed to it. */
  async confirmEmail(token: string): Promise<EmailConfirmed> {
    return this.json<EmailConfirmed>('/auth/email/confirm', { method: 'POST', body: { token } });
  }

  // Unauthenticated: tells the login page which methods to offer.
  async authConfig(): Promise<AuthConfig> {
    return this.json<AuthConfig>('/auth/config');
  }

  async changePassword(currentPassword: string, newPassword: string): Promise<void> {
    await this.json('/auth/me/password', {
      method: 'PUT',
      body: {
        current_password: currentPassword,
        new_password: newPassword,
      },
    });
  }

  /** Every flag the server knows, on or off; an app keeps its own list and reads a flag it does not know as off. */
  async featureFlags(): Promise<FeatureFlagState[]> {
    return (await this.json<{ flags: FeatureFlagState[] }>('/feature-flags')).flags;
  }

  async organizationsWithoutWorkspace(): Promise<OrganizationWithoutWorkspace[]> {
    return this.json<OrganizationWithoutWorkspace[]>('/organizations/without-workspace');
  }

  /** 404 when the caller is not a member. */
  async leavePreview(organizationId: string): Promise<LeavePreview> {
    return this.json<LeavePreview>(`/organizations/${encodeURIComponent(organizationId)}/leave`);
  }

  /** Leave the organization; the answer moves the session to another
   * organization's workspace, or to none. With `deleteOwned`, the agents,
   * devices and cloud boxes the caller owns in its workspaces are deleted
   * first; without, a caller who owns agents there is refused with what they
   * own (`ownedRefusal`). */
  async leaveOrganization(organizationId: string, deleteOwned: boolean): Promise<LeaveResult> {
    return this.json<LeaveResult>(
      `/organizations/${encodeURIComponent(organizationId)}/leave?delete_owned=${deleteOwned}`,
      { method: 'POST' }
    );
  }
}
