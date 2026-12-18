import { describe, expect, it } from 'vitest';
import { sealAgentSecret as sealInBrowser } from '../../chat-ui/src/model/seal-secret';
import { generateSealingKeyPair, sealingKeyId } from './sealed-login';
import { openAgentSecret, type SecretScope } from './sealed-secret';

/**
 * A secret sealed with the web dashboard's WebCrypto sealer
 * (`@switch-console/chat-ui/model/seal-secret`), opened here with the
 * machine's real opener. If either side's envelope or scope binding changes,
 * this fails.
 */
const NOW = new Date('2026-06-01T12:00:00Z');
const EXPECTED = { controllerId: 'controller-1', agentId: 'agent-1' };
const SCOPE: SecretScope = {
  controllerId: 'controller-1',
  agentId: 'agent-1',
  secretId: 'secret-1',
  name: 'EXAMPLE_API_KEY',
  delivery: 'env',
  expiresAt: '2026-07-01T00:00:00+00:00',
};

describe('a secret sealed in the browser', () => {
  it.each<[string, SecretScope, string]>([
    ['an env secret that expires', SCOPE, 'example-value'],
    [
      'a file secret that never expires',
      { ...SCOPE, delivery: 'file', expiresAt: null },
      '-----BEGIN EXAMPLE-----\nnot-a-real-key ✓\n-----END EXAMPLE-----\n',
    ],
  ])('opens with the machine opener: %s', async (_case, scope, value) => {
    const keys = generateSealingKeyPair();
    const sealed = await sealInBrowser({ publicKey: keys.publicKey, scope, value });
    expect(sealed.key_id).toBe(sealingKeyId(keys.publicKey));
    expect(openAgentSecret({ keys, expected: EXPECTED, scope, sealed, now: NOW })).toBe(value);
  });

  it.each<[string, Partial<SecretScope>]>([
    ['secretId', { secretId: 'secret-2' }],
    ['name', { name: 'OTHER_API_KEY' }],
    ['delivery', { delivery: 'file' }],
    ['expiresAt', { expiresAt: null }],
  ])('refuses a scope whose %s changed after sealing', async (_field, change) => {
    const keys = generateSealingKeyPair();
    const sealed = await sealInBrowser({ publicKey: keys.publicKey, scope: SCOPE, value: 'v' });
    const scope = { ...SCOPE, ...change };
    expect(() => openAgentSecret({ keys, expected: EXPECTED, scope, sealed, now: NOW })).toThrow(
      /does not open/
    );
  });

  it('refuses another machine, and another key', async () => {
    const keys = generateSealingKeyPair();
    const sealed = await sealInBrowser({ publicKey: keys.publicKey, scope: SCOPE, value: 'v' });
    const other = { ...EXPECTED, controllerId: 'controller-2' };
    expect(() =>
      openAgentSecret({ keys, expected: other, scope: SCOPE, sealed, now: NOW })
    ).toThrow(/another machine/);
    expect(() =>
      openAgentSecret({ keys, expected: other, scope: { ...SCOPE, ...other }, sealed, now: NOW })
    ).toThrow(/does not open/);
    expect(() =>
      openAgentSecret({
        keys: generateSealingKeyPair(),
        expected: EXPECTED,
        scope: SCOPE,
        sealed,
        now: NOW,
      })
    ).toThrow(/another key/);
  });

  it('refuses to seal an empty value or a scope field holding a line break', async () => {
    const { publicKey } = generateSealingKeyPair();
    await expect(sealInBrowser({ publicKey, scope: SCOPE, value: '' })).rejects.toThrow(
      '1 to 16384 bytes'
    );
    await expect(
      sealInBrowser({ publicKey, scope: { ...SCOPE, secretId: 'a\nb' }, value: 'v' })
    ).rejects.toThrow('line break');
  });
});
