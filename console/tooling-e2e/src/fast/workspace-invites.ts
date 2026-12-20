import { expect } from 'vitest';
import { OWNER_ONLY, SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import { WRITABLE, type FastScenario } from './scenario.ts';

/**
 * An agent inviting people to its owner's workspace (`invite_to_workspace`):
 * a workspace admin's agent makes a shareable link and an invitation to one
 * address, each handed back as a link and listed where Invite people lists
 * the workspace's invitations; an agent acting for no workspace admin is
 * refused; and a bad
 * address is refused before anything is made.
 */
export const workspaceInvites: FastScenario = {
  header: {
    id: 'workspace-invites',
    covers: ['invite_to_workspace', 'DELETE /gateway/tenants/{tenant_id}/invitations/{invitation_id}'],
    lane: 'fast',
    environments: WRITABLE,
    owner: 'platform',
    requires: [],
  },
  async run({ fixtures, names, switchClient, log }) {
    const tenantId = await switchClient.tenantId();
    const buddy = await fixtures.agent('inviter', { ownedByAdmin: true });
    // The harness opens its agents to anyone, and an agent others may address
    // may not invite: like buddy, this one answers only its owner.
    await switchClient.setAddressingPolicy(buddy.id, OWNER_ONLY);
    const revoke = (id: string): void =>
      fixtures.defer(`invitation ${id}`, () => switchClient.revokeInvitation(tenantId, id));

    const link = await switchClient.inviteToWorkspace(buddy, { uses: 3, expires_in_days: 2 });
    revoke(link.id);
    expect(new URL(link.link).pathname).toBe('/invite');
    expect(new URL(link.link).hash).toMatch(/^#token=./);
    expect(link.email).toBeNull();
    expect(link.email_delivery).toBe('not_requested');
    expect(link.role).toBe('member');
    expect(link.uses_remaining).toBe(3);

    const address = `${names.name('invitee')}@e2e.invalid`;
    const addressed = await switchClient.inviteToWorkspace(buddy, { email: address });
    revoke(addressed.id);
    expect(addressed.email).toBe(address);
    // Whether the e-mail went out depends on the stack's relay; the link
    // comes back either way.
    expect(['sent', 'not_configured', 'failed']).toContain(addressed.email_delivery);
    expect(new URL(addressed.link).hash).toMatch(/^#token=./);
    log(`invited ${address}: e-mail ${addressed.email_delivery}`);

    const listed = await switchClient.workspaceInvitations(tenantId);
    const byId = new Map(listed.map((row) => [row.id, row]));
    expect(byId.get(link.id)?.uses_remaining, 'the link is listed with its uses').toBe(3);
    expect(byId.get(addressed.id)?.email, 'the addressed invitation is listed').toBe(address);

    const refusal = async (
      agent: typeof buddy,
      args: Record<string, unknown>,
      status: number
    ): Promise<string> => {
      try {
        await switchClient.callOperation(agent, 'invite_to_workspace', args);
      } catch (error) {
        if (error instanceof SwitchHttpError && error.status === status) return errorDetail(error.body);
        throw error;
      }
      throw new Error(`invite_to_workspace ${JSON.stringify(args)} was accepted`);
    };

    // The registration token's agents act for no workspace admin (on some
    // stacks for nobody at all: the bootstrap account owns them), so they
    // may not invite.
    const other = await fixtures.agent('not-admin');
    await switchClient.setAddressingPolicy(other.id, OWNER_ONLY);
    expect(await refusal(other, {}, 403)).toMatch(
      /Only a workspace admin can invite people|has no owner to invite people for/
    );
    expect(await refusal(buddy, { email: 'not an address' }, 400)).toContain(
      'is not an e-mail address'
    );
  },
};
