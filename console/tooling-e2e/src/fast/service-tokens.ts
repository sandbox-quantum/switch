import { expect } from 'vitest';
import { SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

function serviceErrorCode(rawBody: string): string | null {
  try {
    const parsed = JSON.parse(rawBody) as { error?: { code?: unknown } };
    return typeof parsed?.error?.code === 'string' ? parsed.error.code : null;
  } catch {
    return null;
  }
}

async function gatewayStatus(call: () => Promise<unknown>): Promise<[number, string]> {
  try {
    await call();
  } catch (error) {
    if (error instanceof SwitchHttpError) return [error.status, errorDetail(error.body)];
    throw error;
  }
  return [200, ''];
}

/**
 * Service tokens through the agent routes: an ungranted agent sees no grants
 * and is refused a token for any service with `grant_missing` (or 404 for an
 * unknown service), another agent cannot query its grants or mint a token
 * under its id, an unauthenticated caller is refused with 401, and another
 * workspace member sending a valid GrantBody cannot grant a service to an
 * agent they do not own.
 *
 * @property connector.token-only-to-granted
 */
export const serviceTokenAccess: FastScenario = {
  header: {
    id: 'service-token-access',
    covers: [
      'GET /agents/{agent_id}/service-grants',
      'POST /agents/{agent_id}/service-tokens/{service}',
      'PUT /gateway/agents/{agent_id}/service-grants/{service}',
    ],
    lane: 'fast',
    environments: ['ephemeral'],
    owner: 'platform',
    requires: [],
  },
  async run({ fixtures, names, switchClient }) {
    const target = await switchClient.registerAgentAsUser({
      name: names.name('tok-target'),
      description: `Switch end-to-end harness service-token target (run ${names.runId}).`,
    });
    fixtures.defer(`the service-token target agent ${target.name}`, () =>
      switchClient.deleteAgentByName(target.name)
    );
    const bystander = await fixtures.agent('tok-other');

    // Ungranted agent lists no grants.
    const grants = await switchClient.agentServiceGrants(target);
    expect(grants, 'a freshly registered agent should hold no service grants').toEqual([]);

    // Ungranted agent is refused a service token for known catalog services with 403 grant_missing.
    for (const service of ['github', 'linear', 'datadog']) {
      const attempt = await switchClient.agentAttemptRaw(
        target,
        'POST',
        `/agents/${encodeURIComponent(target.id)}/service-tokens/${encodeURIComponent(service)}`,
        null
      );
      expect(
        attempt.status,
        `ungranted agent asking for ${service} token (${attempt.detail})`
      ).toBe(403);
      expect(
        serviceErrorCode(attempt.rawBody),
        `ungranted agent asking for ${service} token should fail with grant_missing (got: ${attempt.rawBody})`
      ).toBe('grant_missing');
    }

    // Unknown service is refused with 404.
    const unknown = await switchClient.agentAttemptRaw(
      target,
      'POST',
      `/agents/${encodeURIComponent(target.id)}/service-tokens/no-such-service`,
      null
    );
    expect(unknown.status, `unknown service (${unknown.detail})`).toBe(404);

    // Another agent cannot read target's grants or request tokens on target's path.
    const otherGrants = await switchClient.agentAttemptRaw(
      bystander,
      'GET',
      `/agents/${encodeURIComponent(target.id)}/service-grants`,
      null
    );
    expect(otherGrants.status, 'another agent reading service grants').toBe(403);
    expect(serviceErrorCode(otherGrants.rawBody)).toBe('forbidden');

    const otherToken = await switchClient.agentAttemptRaw(
      bystander,
      'POST',
      `/agents/${encodeURIComponent(target.id)}/service-tokens/github`,
      null
    );
    expect(otherToken.status, 'another agent requesting a service token').toBe(403);
    expect(serviceErrorCode(otherToken.rawBody)).toBe('forbidden');

    // Unauthenticated request to the token route is refused.
    const unauth = await switchClient.statusWithoutCredentials(
      'POST',
      `/agents/${encodeURIComponent(target.id)}/service-tokens/github`
    );
    expect(unauth.status, 'unauthenticated service token request').toBe(401);

    // Another workspace member sending a valid GrantBody cannot grant a service
    // to an agent they do not own (reaches `_owned_agent`, not 422 validation).
    const member = await fixtures.account('non-owner');
    const [grantStatus, grantDetail] = await gatewayStatus(() =>
      member.client.setServiceGrant(target.id, 'github', { access: 'read', resources: {} })
    );
    expect(
      [403, 404],
      `non-owner attempting to grant a service to another person's agent (${grantDetail})`
    ).toContain(grantStatus);
  },
};
