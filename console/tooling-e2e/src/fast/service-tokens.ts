import { expect } from 'vitest';
import { SwitchHttpError, errorDetail } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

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
 * and is refused a token for any service, another agent cannot query its
 * grants or mint a token under its id, an unauthenticated caller is refused
 * with 401, and another workspace member cannot grant a service to an agent
 * they do not own.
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
  async run({ fixtures, switchClient }) {
    const target = await fixtures.agent('tok-target');
    const bystander = await fixtures.agent('tok-other');

    // Ungranted agent lists no grants.
    const grants = await switchClient.agentServiceGrants(target);
    expect(grants, 'a freshly registered agent should hold no service grants').toEqual([]);

    // Ungranted agent is refused a service token for known and unknown services.
    for (const service of ['github', 'linear', 'datadog', 'no-such-service']) {
      const attempt = await switchClient.agentAttempt(
        target,
        'POST',
        `/agents/${encodeURIComponent(target.id)}/service-tokens/${encodeURIComponent(service)}`,
        null
      );
      expect(
        attempt.status,
        `ungranted agent asking for ${service} token (${attempt.detail})`
      ).toBeGreaterThanOrEqual(400);
      expect(attempt.status).toBeLessThan(500);
    }

    // Another agent cannot read target's grants or request tokens on target's path.
    const otherGrants = await switchClient.agentAttempt(
      bystander,
      'GET',
      `/agents/${encodeURIComponent(target.id)}/service-grants`,
      null
    );
    expect(otherGrants.status, 'another agent reading service grants').toBe(403);

    const otherToken = await switchClient.agentAttempt(
      bystander,
      'POST',
      `/agents/${encodeURIComponent(target.id)}/service-tokens/github`,
      null
    );
    expect(otherToken.status, 'another agent requesting a service token').toBe(403);

    // Unauthenticated request to the token route is refused.
    const unauth = await switchClient.statusWithoutCredentials(
      'POST',
      `/agents/${encodeURIComponent(target.id)}/service-tokens/github`
    );
    expect(unauth.status, 'unauthenticated service token request').toBe(401);

    // Another workspace member cannot grant a service to an agent they do not own.
    const member = await fixtures.account('non-owner');
    const [grantStatus] = await gatewayStatus(() =>
      member.client.statusWithSession(
        'PUT',
        `/gateway/agents/${encodeURIComponent(target.id)}/service-grants/github`
      ).then((probe) => {
        if (probe.status >= 400) {
          throw new SwitchHttpError('PUT', 'service-grants', probe.status, '');
        }
      })
    );
    expect(
      [403, 404, 422],
      'non-owner attempting to grant a service to another person’s agent'
    ).toContain(grantStatus);
  },
};
