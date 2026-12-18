import { generateSealingKeyPair, sealProviderLogin } from '@switch-console/agent-providers';
import { expect, it } from 'vitest';
import { SealedLogins } from './sealed-logins';

it('keeps the login it last opened for a provider, until Switch has none for it', async () => {
  const keys = generateSealingKeyPair();
  let given: { sealed: unknown; revision: number } | null = {
    sealed: sealProviderLogin({
      publicKey: keys.publicKey,
      controllerId: 'controller-1',
      provider: 'copilot',
      login: { kind: 'api-key', credential: 'token-placeholder' },
    }),
    revision: 3,
  };
  const logins = new SealedLogins({
    client: { sealedLogin: async () => given as never },
    keys,
    controllerId: 'controller-1',
  });
  expect(logins.latest('copilot')).toBeNull();
  await logins.fetch('copilot');
  expect(logins.latest('copilot')).toMatchObject({
    provider: 'copilot',
    credential: 'token-placeholder',
    revision: '3',
  });
  given = null;
  await logins.fetch('copilot');
  expect(logins.latest('copilot')).toBeNull();
});
