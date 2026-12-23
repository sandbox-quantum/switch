import type {
  DecisionSaveResult,
  DecisionSettings,
  DecisionSettingsInput,
  DecisionTestInput,
  DecisionTestOutcome,
  DefaultRouting,
} from '../contracts/decision-routing';
import type { DefaultRoutingMode } from '../contracts/room-settings';
import {
  type ApiKeyDetail,
  type CreateApiKeyResult,
  type ApiKeyLifetime,
  type WorkspaceGuardrails,
  type TenantRole,
  type OrganizationRole,
  type TenantMembership,
  type Member,
  type OwnershipKind,
  type OwnershipTransferResult,
  type MemberRemovalPreview,
  type MemberRemovalResult,
  type OrganizationMember,
  type OrganizationAuditEvent,
  type CurrentOrganization,
  type OrganizationGuardrails,
  type OrganizationWorkspace,
  type WorkspaceArchiveState,
  type OrganizationMemberWorkspace,
  type DeletedBelongings,
  type OrganizationServiceSetting,
  type OrganizationServices,
  type OrganizationMemberEntry,
  type OrganizationInvitation,
  type OrganizationInviteLink,
  type CreatedOrganizationInviteLink,
  type OrganizationInviteLinkInput,
  type OrganizationIssue,
  ORGANIZATION_AUDIT_PAGE,
  type Invitation,
  type CreatedInvitation,
  type CreateInvitationInput,
  type RetentionPolicy,
  type RetentionPreview,
  type PrivateChannelRoom,
  type MakeRoomsPrivateResult,
  type AskPlatformResult,
  MAKE_PRIVATE_MAX,
  type Person,
  type Erasure,
  type EcosystemGraphData,
  type CurrentTenant,
  type UsageTotal,
  type Budget,
  type BudgetCreate,
  type BudgetUpdate,
} from '../contracts/workspace';
import { refusalOf } from '../model/refusals';
import type { ChatsClientDeps, ChatsRequest } from './chats-client';
import {
  type DecisionSettingsJson,
  type DecisionTestJson,
  type DefaultRoutingJson,
  decisionRefusalFromBody,
  decisionSettingsBody,
  decisionSettingsFromJson,
  decisionTestOutcomeFromJson,
  defaultRoutingFromJson,
} from './decision-routing-wire';

function organizationWorkspacePath(workspaceId: string, rest = ''): string {
  return `/organizations/current/workspaces/${encodeURIComponent(workspaceId)}${rest}`;
}

// ── Decision routing ──────────────────────────────────────────────────────
/** A read whose route a server may not have: null for its 404. */
async function jsonOrAbsent<T>(
  call: Pick<ChatsClientDeps, 'call'>['call'],
  path: string
): Promise<T | null> {
  try {
    return (await (await call(path, {})).json()) as T;
  } catch (err) {
    if (refusalOf(err)?.status === 404) return null;
    throw err;
  }
}

/** The workspace and its organization: members, roles, invitations and workspaces, data retention, private-channel rooms, erasing a person, usage and budgets, routing defaults, API keys, guardrails and the ecosystem graph. */
export class WorkspaceClient {
  constructor(private readonly deps: Pick<ChatsClientDeps, 'call'>) {}

  private async json<T>(path: string, request: ChatsRequest = {}): Promise<T> {
    return (await this.deps.call(path, request)).json() as Promise<T>;
  }

  private async none(path: string, request: ChatsRequest): Promise<void> {
    await this.deps.call(path, request);
  }

  /** The caller's own keys. */
  async apiKeys(): Promise<ApiKeyDetail[]> {
    return this.json<ApiKeyDetail[]>('/api-keys');
  }

  /** Every key in the workspace, for its admins. */
  async workspaceApiKeys(): Promise<ApiKeyDetail[]> {
    return this.json<ApiKeyDetail[]>('/api-keys/workspace');
  }

  async createApiKey(label: string, expiresInDays: ApiKeyLifetime): Promise<CreateApiKeyResult> {
    return this.json<CreateApiKeyResult>('/api-keys', {
      method: 'POST',
      body: { label, expires_in_days: expiresInDays },
    });
  }

  async revealApiKey(keyId: string): Promise<string> {
    return (await this.json<{ key: string }>(`/api-keys/${encodeURIComponent(keyId)}/reveal`)).key;
  }

  async deleteApiKey(keyId: string): Promise<void> {
    await this.json<{ ok: boolean }>(`/api-keys/${encodeURIComponent(keyId)}`, {
      method: 'DELETE',
    });
  }

  async workspaceGuardrails(): Promise<WorkspaceGuardrails> {
    return this.json<WorkspaceGuardrails>('/workspace/guardrails');
  }

  async members(tenantId: string): Promise<Member[]> {
    return this.json<Member[]>(`/tenants/${encodeURIComponent(tenantId)}/members`);
  }

  // Owner only, and only once the workspace is empty: the server refuses
  // otherwise, listing what is left.
  async deleteWorkspace(tenantId: string, name: string): Promise<void> {
    await this.json(`/tenants/${encodeURIComponent(tenantId)}`, {
      method: 'DELETE',
      body: { name },
    });
  }

  /** Rename the bound workspace. The server trims the name and answers with
   * it as stored. */
  async renameWorkspace(tenantId: string, name: string): Promise<{ id: string; name: string }> {
    return this.json(`/tenants/${encodeURIComponent(tenantId)}`, {
      method: 'PATCH',
      body: { name },
    });
  }

  // The current owner or the platform operator, to a current member of the workspace.
  async transferOwnership(
    kind: OwnershipKind,
    id: string,
    newOwnerId: string
  ): Promise<OwnershipTransferResult> {
    return this.json<OwnershipTransferResult>('/ownership/transfer', {
      method: 'POST',
      body: {
        kind,
        id,
        new_owner_id: newOwnerId,
      },
    });
  }

  async updateMemberRole(tenantId: string, userId: string, role: TenantRole): Promise<Member> {
    return this.json<Member>(
      `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}`,
      { method: 'PATCH', body: { role } }
    );
  }

  async previewMemberRemoval(tenantId: string, userId: string): Promise<MemberRemovalPreview> {
    return this.json<MemberRemovalPreview>(
      `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}/removal`
    );
  }

  async removeMember(tenantId: string, userId: string): Promise<MemberRemovalResult> {
    return this.json<MemberRemovalResult>(
      `/tenants/${encodeURIComponent(tenantId)}/members/${encodeURIComponent(userId)}`,
      { method: 'DELETE' }
    );
  }

  async currentOrganization(): Promise<CurrentOrganization> {
    return this.json<CurrentOrganization>('/organizations/current');
  }

  async organizationGuardrails(): Promise<OrganizationGuardrails> {
    return this.json('/organizations/current/guardrails');
  }

  /** Connect a policy, checked with Switch Trust first; refused when it
   * refuses the policy ID or the key. */
  async connectOrganizationGuardrails(
    policyId: string,
    apiKey: string
  ): Promise<OrganizationGuardrails> {
    return this.json('/organizations/current/guardrails', {
      method: 'PUT',
      body: {
        policy_id: policyId,
        api_key: apiKey,
      },
    });
  }

  /** Turn sharing managed agents' instructions with Switch Trust's agent
   * inventory on or off; refused while no policy is connected. */
  async setOrganizationGuardrailsSharing(
    shareAgentInstructions: boolean
  ): Promise<OrganizationGuardrails> {
    return this.json('/organizations/current/guardrails', {
      method: 'PATCH',
      body: {
        share_agent_instructions: shareAgentInstructions,
      },
    });
  }

  async disconnectOrganizationGuardrails(): Promise<OrganizationGuardrails> {
    return this.json('/organizations/current/guardrails', { method: 'DELETE' });
  }

  /** Rename the organization; its admins only. */
  async renameOrganization(name: string): Promise<{ id: string; name: string }> {
    return this.json('/organizations/current', { method: 'PATCH', body: { name } });
  }

  async organizationWorkspaces(): Promise<OrganizationWorkspace[]> {
    return this.json<OrganizationWorkspace[]>('/organizations/current/workspaces');
  }

  /** Rename one of the organization's workspaces, from the organization. */
  async renameOrganizationWorkspace(
    workspaceId: string,
    name: string
  ): Promise<{ id: string; name: string }> {
    return this.json(organizationWorkspacePath(workspaceId), { method: 'PATCH', body: { name } });
  }

  /** Make exactly `userIds` the workspace's admins among its members who are
   * not organization admins; the rest become members. All or nothing. */
  async setOrganizationWorkspaceAdmins(
    workspaceId: string,
    userIds: string[]
  ): Promise<{ id: string; name: string; admins: string[] }> {
    return this.json(organizationWorkspacePath(workspaceId, '/admins'), {
      method: 'PUT',
      body: {
        user_ids: userIds,
      },
    });
  }

  async archiveOrganizationWorkspace(workspaceId: string): Promise<WorkspaceArchiveState> {
    return this.json(organizationWorkspacePath(workspaceId, '/archive'), { method: 'POST' });
  }

  async restoreOrganizationWorkspace(workspaceId: string): Promise<WorkspaceArchiveState> {
    return this.json(organizationWorkspacePath(workspaceId, '/restore'), { method: 'POST' });
  }

  /** Add someone already in the organization to one of its workspaces. */
  async addToOrganizationWorkspace(
    workspaceId: string,
    userId: string,
    role: TenantRole
  ): Promise<OrganizationMemberWorkspace> {
    return this.json(organizationWorkspacePath(workspaceId, '/members'), {
      method: 'POST',
      body: {
        user_id: userId,
        role,
      },
    });
  }

  async changeOrganizationWorkspaceRole(
    workspaceId: string,
    userId: string,
    role: TenantRole
  ): Promise<OrganizationMemberWorkspace> {
    return this.json(
      organizationWorkspacePath(workspaceId, `/members/${encodeURIComponent(userId)}`),
      { method: 'PATCH', body: { role } }
    );
  }

  async previewOrganizationWorkspaceRemoval(
    workspaceId: string,
    userId: string
  ): Promise<MemberRemovalPreview> {
    return this.json(
      organizationWorkspacePath(workspaceId, `/members/${encodeURIComponent(userId)}/removal`)
    );
  }

  /** With `deleteOwned`, the agents, devices and cloud box the person owns
   * there are deleted first; without, a person who owns agents there is
   * refused with what they own (`ownedRefusal`). */
  async removeFromOrganizationWorkspace(
    workspaceId: string,
    userId: string,
    deleteOwned: boolean
  ): Promise<MemberRemovalResult & { deleted: DeletedBelongings | null }> {
    return this.json(
      organizationWorkspacePath(
        workspaceId,
        `/members/${encodeURIComponent(userId)}${deleteOwned ? '?delete_owned=true' : ''}`
      ),
      { method: 'DELETE' }
    );
  }

  /** An invite link to one of the organization's workspaces. */
  async inviteToOrganizationWorkspace(
    workspaceId: string,
    input: CreateInvitationInput
  ): Promise<CreatedInvitation> {
    return this.json(organizationWorkspacePath(workspaceId, '/invitations'), {
      method: 'POST',
      body: input,
    });
  }

  /** Add a workspace to the current organization. The session stays where it is. */
  async createOrganizationWorkspace(name: string): Promise<TenantMembership> {
    return this.json<TenantMembership>('/organizations/current/workspaces', {
      method: 'POST',
      body: { name },
    });
  }

  async organizationServices(): Promise<OrganizationServices> {
    return this.json<OrganizationServices>('/organizations/current/services');
  }

  /** Set a service for every workspace; `warning` says what could not be revoked yet. */
  async setOrganizationService(
    service: string,
    setting: OrganizationServiceSetting
  ): Promise<{ warning: string | null }> {
    return this.json(`/organizations/current/services/${encodeURIComponent(service)}`, {
      method: 'PUT',
      body: setting,
    });
  }

  /** Give up the organization's say in a service. */
  async clearOrganizationService(service: string): Promise<{ warning: string | null }> {
    return this.json(`/organizations/current/services/${encodeURIComponent(service)}`, {
      method: 'DELETE',
    });
  }

  async organizationMembers(): Promise<OrganizationMemberEntry[]> {
    return this.json<OrganizationMemberEntry[]>('/organizations/current/members');
  }

  async updateOrganizationRole(
    userId: string,
    role: OrganizationRole
  ): Promise<OrganizationMember> {
    return this.json<OrganizationMember>(
      `/organizations/current/members/${encodeURIComponent(userId)}`,
      { method: 'PATCH', body: { role } }
    );
  }

  /** The warning names sign-ins that could not be revoked at a vendor, if any.
   * With `deleteOwned`, the agents, devices and cloud boxes the person owns in
   * the organization's workspaces are deleted first; without, a person who owns
   * agents there is refused with what they own (`ownedRefusal`). */
  async removeOrganizationMember(
    userId: string,
    deleteOwned: boolean
  ): Promise<{ warning: string | null; deleted: DeletedBelongings | null }> {
    return this.json<{ warning: string | null; deleted: DeletedBelongings | null }>(
      `/organizations/current/members/${encodeURIComponent(userId)}${deleteOwned ? '?delete_owned=true' : ''}`,
      { method: 'DELETE' }
    );
  }

  async organizationInvitations(): Promise<OrganizationInvitation[]> {
    return this.json<OrganizationInvitation[]>('/organizations/current/invitations');
  }

  async inviteToOrganization(
    email: string,
    role: OrganizationRole
  ): Promise<OrganizationInvitation> {
    return this.json<OrganizationInvitation>('/organizations/current/invitations', {
      method: 'POST',
      body: {
        email,
        role,
      },
    });
  }

  async resendOrganizationInvitation(id: string): Promise<void> {
    await this.none(`/organizations/current/invitations/${encodeURIComponent(id)}/resend`, {
      method: 'POST',
    });
  }

  async revokeOrganizationInvitation(id: string): Promise<void> {
    await this.none(`/organizations/current/invitations/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    });
  }

  async organizationInviteLinks(): Promise<OrganizationInviteLink[]> {
    return this.json<OrganizationInviteLink[]>('/organizations/current/invitation-links');
  }

  async createOrganizationInviteLink(
    input: OrganizationInviteLinkInput
  ): Promise<CreatedOrganizationInviteLink> {
    return this.json<CreatedOrganizationInviteLink>('/organizations/current/invitation-links', {
      method: 'POST',
      body: input,
    });
  }

  async revokeOrganizationInviteLink(id: string): Promise<void> {
    await this.none(`/organizations/current/invitation-links/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    });
  }

  /** Its admins only, and the platform operator while it has none. */
  async organizationIssues(): Promise<OrganizationIssue[]> {
    return this.json<OrganizationIssue[]>('/organizations/current/issues');
  }

  /** One page of the organization's audit log, newest first: the most recent
   * events, or those before `before` (an `occurred_at` from an earlier page). */
  async organizationAuditEvents(before: string | null): Promise<OrganizationAuditEvent[]> {
    const query = new URLSearchParams({ limit: String(ORGANIZATION_AUDIT_PAGE) });
    if (before !== null) query.set('before', before);
    return this.json<OrganizationAuditEvent[]>(`/organizations/current/audit-events?${query}`);
  }

  async retentionPolicy(tenantId: string): Promise<RetentionPolicy> {
    return this.json<RetentionPolicy>(`/tenants/${encodeURIComponent(tenantId)}/retention`);
  }

  async previewRetentionPolicy(tenantId: string, days: number): Promise<RetentionPreview> {
    return this.json<RetentionPreview>(
      `/tenants/${encodeURIComponent(tenantId)}/retention/preview?days=${encodeURIComponent(days)}`
    );
  }

  async setRetentionPolicy(tenantId: string, days: number): Promise<RetentionPolicy> {
    return this.json<RetentionPolicy>(`/tenants/${encodeURIComponent(tenantId)}/retention`, {
      method: 'PUT',
      body: { message_retention_days: days },
    });
  }

  async clearRetentionPolicy(tenantId: string): Promise<RetentionPolicy> {
    return this.json<RetentionPolicy>(`/tenants/${encodeURIComponent(tenantId)}/retention`, {
      method: 'DELETE',
    });
  }

  /** How many rooms the review page would list. One query; no platform. */
  async countPrivateChannelRooms(tenantId: string): Promise<number> {
    const result = await this.json<{ count: number }>(
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/count`
    );
    return result.count;
  }

  /** Ask the messaging apps about a batch of rooms of unrecorded type; the
   * answers are saved on the rooms. */
  async askPlatformAboutRooms(tenantId: string): Promise<AskPlatformResult> {
    return this.json<AskPlatformResult>(
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/ask-platform`,
      { method: 'POST', body: {} }
    );
  }

  /** The Public rooms bound to a private channel, a group, a DM or a channel
   * of unrecorded type. A dry run: changes nothing, calls no platform. */
  async previewPrivateChannelRooms(tenantId: string): Promise<PrivateChannelRoom[]> {
    const result = await this.json<{ rooms: PrivateChannelRoom[] }>(
      `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms`
    );
    return result.rooms;
  }

  // One request per `MAKE_PRIVATE_MAX` rooms, one after another.
  async makeRoomsPrivate(tenantId: string, roomIds: string[]): Promise<MakeRoomsPrivateResult> {
    const done: MakeRoomsPrivateResult = { changed: [], skipped: [] };
    for (let start = 0; start < roomIds.length; start += MAKE_PRIVATE_MAX) {
      const chunk = roomIds.slice(start, start + MAKE_PRIVATE_MAX);
      const result = await this.json<MakeRoomsPrivateResult>(
        `/tenants/${encodeURIComponent(tenantId)}/private-channel-rooms/make-private`,
        { method: 'POST', body: { room_ids: chunk } }
      );
      done.changed.push(...result.changed);
      done.skipped.push(...result.skipped);
    }
    return done;
  }

  async people(tenantId: string): Promise<Person[]> {
    return this.json<Person[]>(`/tenants/${encodeURIComponent(tenantId)}/people`);
  }

  async erasures(tenantId: string): Promise<Erasure[]> {
    return this.json<Erasure[]>(`/tenants/${encodeURIComponent(tenantId)}/erasures`);
  }

  async erasePeople(tenantId: string, people: Person[]): Promise<Erasure> {
    return this.json<Erasure>(`/tenants/${encodeURIComponent(tenantId)}/erasures`, {
      method: 'POST',
      body: {
        external_user_ids: people.filter((p) => p.kind === 'identity').map((p) => p.id),
        former_sender_ids: people.filter((p) => p.kind === 'former').map((p) => p.id),
        member_client_ids: people.filter((p) => p.kind === 'member').map((p) => p.id),
      },
    });
  }

  async invitations(tenantId: string): Promise<Invitation[]> {
    return this.json<Invitation[]>(`/tenants/${encodeURIComponent(tenantId)}/invitations`);
  }

  async createInvitation(
    tenantId: string,
    input: CreateInvitationInput
  ): Promise<CreatedInvitation> {
    return this.json<CreatedInvitation>(`/tenants/${encodeURIComponent(tenantId)}/invitations`, {
      method: 'POST',
      body: input,
    });
  }

  async revokeInvitation(tenantId: string, invitationId: string): Promise<void> {
    await this.json(
      `/tenants/${encodeURIComponent(tenantId)}/invitations/${encodeURIComponent(invitationId)}`,
      { method: 'DELETE' }
    );
  }

  async ecosystemGraph(): Promise<EcosystemGraphData | null> {
    return this.json<EcosystemGraphData>('/ecosystem/graph');
  }

  /** The current workspace as the server sees the caller in it. Throws rather
   * than answering null: what the dashboard lets someone open is worked out
   * from it, so a failed read must not look like "not an admin". */
  async currentTenant(): Promise<CurrentTenant> {
    return this.json<CurrentTenant>('/tenants/current');
  }

  async usage(tenantId: string, since: Date, until: Date): Promise<UsageTotal[] | null> {
    const params = new URLSearchParams({
      since: since.toISOString(),
      until: until.toISOString(),
    });
    return this.json<UsageTotal[]>(`/tenants/${encodeURIComponent(tenantId)}/usage?${params}`);
  }

  async budgets(tenantId: string): Promise<Budget[] | null> {
    return this.json<Budget[]>(`/tenants/${encodeURIComponent(tenantId)}/budgets`);
  }

  async createBudget(tenantId: string, body: BudgetCreate): Promise<Budget> {
    return this.json<Budget>(`/tenants/${encodeURIComponent(tenantId)}/budgets`, {
      method: 'POST',
      body: body,
    });
  }

  async updateBudget(tenantId: string, budgetId: string, body: BudgetUpdate): Promise<Budget> {
    return this.json<Budget>(
      `/tenants/${encodeURIComponent(tenantId)}/budgets/${encodeURIComponent(budgetId)}`,
      {
        method: 'PUT',
        body: body,
      }
    );
  }

  async deleteBudget(tenantId: string, budgetId: string): Promise<void> {
    await this.deps.call(
      `/tenants/${encodeURIComponent(tenantId)}/budgets/${encodeURIComponent(budgetId)}`,
      { method: 'DELETE' }
    );
  }

  /** Save the workspace's decision settings. A refusal of the values (an own
   * endpoint where the server takes none, a model named, a bad URL) answers
   * `refused` with the server's reason and code; anything else throws. */
  async updateDecisionSettings(input: DecisionSettingsInput): Promise<DecisionSaveResult> {
    try {
      const json = await this.json<DecisionSettingsJson>('/decision-settings', {
        method: 'PUT',
        body: decisionSettingsBody(input),
      });
      return { kind: 'saved', settings: decisionSettingsFromJson(json) };
    } catch (err) {
      const refused = refusalOf(err);
      const refusal =
        refused !== null && (refused.status === 400 || refused.status === 422)
          ? decisionRefusalFromBody(refused.body)
          : null;
      if (refusal !== null) return { kind: 'refused', refusal };
      throw err;
    }
  }

  /** Where the workspace's Auto-route decisions come from, its admins only. Null on a server without Auto-route, which has no such route. */
  async decisionSettings(): Promise<DecisionSettings | null> {
    const json = await jsonOrAbsent<DecisionSettingsJson>(this.deps.call, '/decision-settings');
    return json === null ? null : decisionSettingsFromJson(json);
  }

  /** The routing every room of the workspace follows until it chooses its own, its admins only. Null on a server that predates a workspace default. */
  async defaultRouting(): Promise<DefaultRouting | null> {
    const json = await jsonOrAbsent<DefaultRoutingJson>(
      this.deps.call,
      '/decision-settings/default-routing'
    );
    return json === null ? null : defaultRoutingFromJson(json);
  }

  /** Run one sample decision against the endpoint as entered, or the server's model. */
  async testDecisionSettings(input: DecisionTestInput): Promise<DecisionTestOutcome> {
    return decisionTestOutcomeFromJson(
      await this.json<DecisionTestJson>('/decision-settings/test', {
        method: 'POST',
        body: decisionSettingsBody(input),
      })
    );
  }

  /** Set the workspace's default routing, or null to follow the server's. */
  async updateDefaultRouting(mode: DefaultRoutingMode | null): Promise<DefaultRouting> {
    return defaultRoutingFromJson(
      await this.json<DefaultRoutingJson>('/decision-settings/default-routing', {
        method: 'PUT',
        body: { mode },
      })
    );
  }
}
