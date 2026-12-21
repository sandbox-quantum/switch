import { describe, expect, it } from 'vitest';
import {
  junieServiceAccountCredential as providersCredential,
  parseJunieServiceAccount,
} from '../../../agent-providers/src/junie/service-account';
import { junieServiceAccountCredential, junieServiceAccountReady } from './junie-service-account';

describe("a JetBrains service account given as Junie's API key login", () => {
  it('is the credential agent-providers makes, which a machine reads back', () => {
    const draft = { id: ' client-id ', secret: 'client-secret', workspace: 'ws-1' };
    const credential = junieServiceAccountCredential(draft);
    expect(credential).toBe(
      providersCredential({ id: 'client-id', secret: 'client-secret', workspace: 'ws-1' })
    );
    expect(parseJunieServiceAccount(credential)).toEqual({
      id: 'client-id',
      secret: 'client-secret',
      workspace: 'ws-1',
    });
    expect(junieServiceAccountCredential({ ...draft, workspace: ' ' })).toBe(
      providersCredential({ id: 'client-id', secret: 'client-secret' })
    );
  });

  it('needs its client ID and secret, each one word', () => {
    expect(junieServiceAccountReady({ id: 'a', secret: '', workspace: '' })).toBe(false);
    expect(junieServiceAccountReady({ id: 'a', secret: 'b', workspace: '' })).toBe(true);
    expect(() => junieServiceAccountCredential({ id: '', secret: 'b', workspace: '' })).toThrow(
      /client ID/
    );
    expect(() =>
      junieServiceAccountCredential({ id: 'a', secret: 'two words', workspace: '' })
    ).toThrow(/client secret/);
  });
});
