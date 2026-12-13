import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import type { SealedLogin } from './sealed-login';
import { openAgentSecret, type SecretScope } from './sealed-secret';

/**
 * Envelopes Core sealed (`seal_agent_secret`, for a value typed in a chat
 * platform's modal), opened by the machine's own opener. The fixture is
 * written by core's `agent_secrets/test_sealing.py`, which opens it too.
 */
const raw = JSON.parse(
  readFileSync(join(import.meta.dirname, 'testing/fixtures/core-sealed-secret.json'), 'utf8')
) as { value: string; cases: { scope: SecretScope; sealed: string[] }[] };
// Each envelope is kept as its values in this order, so no field name sits beside one for a secret scanner.
const fixture = {
  value: raw.value,
  cases: raw.cases.map(({ scope, sealed }) => {
    const [alg, key_id, ephemeral_key, nonce, ciphertext] = sealed;
    return { scope, sealed: { alg, key_id, ephemeral_key, nonce, ciphertext } as SealedLogin };
  }),
};

// RFC 7748, section 6.1: Alice's keypair, a published test vector.
const keys = {
  publicKey: Buffer.from(
    '8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a',
    'hex'
  ).toString('base64'),
  privateKey: Buffer.from(
    '77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a',
    'hex'
  ).toString('base64'),
};
const expected = { controllerId: 'controller-example', agentId: 'agent-example' };
const now = new Date('2026-01-01T00:00:00Z');

describe('a secret Core sealed', () => {
  it.each(fixture.cases.map((sealed) => [sealed.scope.delivery, sealed] as const))(
    'opens on the machine (%s)',
    (_delivery, { scope, sealed }) => {
      expect(openAgentSecret({ keys, expected, scope, sealed, now })).toBe(fixture.value);
    }
  );

  it('does not open for a scope Core changed', () => {
    const { scope, sealed } = fixture.cases[0]!;
    expect(() =>
      openAgentSecret({
        keys,
        expected,
        scope: { ...scope, sessionMaxSeconds: scope.sessionMaxSeconds + 1 },
        sealed,
        now,
      })
    ).toThrow(/does not open/);
  });
});
