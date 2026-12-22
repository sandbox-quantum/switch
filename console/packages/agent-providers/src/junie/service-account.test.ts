import { describe, expect, it } from 'vitest';
import { providerLoginEnvironment } from '../host/provider-login';
import { PROVIDER_RUNTIMES } from '../providers/registry';
import {
  junieApiKeyEnvironment,
  junieServiceAccountCredential,
  parseJunieServiceAccount,
} from './service-account';

const ACCOUNT = { id: 'client-id-placeholder', secret: 'client-secret-placeholder' };

describe("Junie's api-key login", () => {
  it('holds a Junie API key as it is, in JUNIE_API_KEY alone', () => {
    expect(parseJunieServiceAccount('junie-key-placeholder')).toBeNull();
    expect(junieApiKeyEnvironment('junie-key-placeholder')).toEqual({
      JUNIE_API_KEY: 'junie-key-placeholder',
    });
  });

  it('holds a JetBrains service account in the three variables Junie reads, with no API key', () => {
    const credential = junieServiceAccountCredential({ ...ACCOUNT, workspace: 'ws-placeholder' });
    expect(parseJunieServiceAccount(credential)).toEqual({
      ...ACCOUNT,
      workspace: 'ws-placeholder',
    });
    expect(junieApiKeyEnvironment(credential)).toEqual({
      JUNIE_API_KEY: '',
      JUNIE_SERVICE_ACCOUNT_ID: ACCOUNT.id,
      JUNIE_SERVICE_ACCOUNT_SECRET: ACCOUNT.secret,
      JUNIE_WORKSPACE_ID: 'ws-placeholder',
    });
  });

  it("leaves the workspace blank for the account's default", () => {
    const credential = junieServiceAccountCredential(ACCOUNT);
    expect(JSON.parse(credential)).toEqual({ v: 1, service_account: ACCOUNT });
    expect(junieApiKeyEnvironment(credential).JUNIE_WORKSPACE_ID).toBe('');
  });

  it('refuses JSON that is not a service account, and a service account missing its secret', () => {
    expect(() => parseJunieServiceAccount('{"v":1}')).toThrow(/neither/);
    expect(() => parseJunieServiceAccount('{not json')).toThrow(/neither/);
    expect(() => junieServiceAccountCredential({ id: 'x', secret: '' })).toThrow();
    expect(() => junieServiceAccountCredential({ id: 'x', secret: 'two words' })).toThrow();
  });

  it("reaches a Junie session through the provider's login environment, on a box as elsewhere", () => {
    const junie = PROVIDER_RUNTIMES.find((runtime) => runtime.id === 'junie')!;
    expect(junie.box?.loginKinds).toContain('api-key');
    const env = providerLoginEnvironment('/root', {
      status: 'connected',
      revision: '1',
      provider: 'junie',
      kind: 'api-key',
      credential: junieServiceAccountCredential(ACCOUNT),
    });
    expect(env.JUNIE_SERVICE_ACCOUNT_ID).toBe(ACCOUNT.id);
    expect(env.JUNIE_API_KEY).toBe('');
  });
});
