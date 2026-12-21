import { describe, expect, it } from 'vitest';
import { googleCredentialsAs, vertexFrom, vertexLoginCredential } from './vertex-login';

const key = JSON.stringify({
  type: 'service_account',
  client_email: 'claude@my-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n',
});

describe('vertexLoginCredential', () => {
  it('carries the project, region and Google credential as the machine reads them', () => {
    expect(
      JSON.parse(
        vertexLoginCredential({ project: ' my-project ', region: 'global', googleCredentials: key })
      )
    ).toEqual({ v: 1, project: 'my-project', region: 'global', credentials: JSON.parse(key) });
  });

  it('says what is wrong before anything is sealed', () => {
    expect(() =>
      vertexLoginCredential({ project: 'X', region: 'global', googleCredentials: key })
    ).toThrow('not a Google Cloud project id');
    expect(() =>
      vertexLoginCredential({ project: 'my-project', region: 'global', googleCredentials: '{' })
    ).toThrow('not JSON');
    expect(() =>
      vertexLoginCredential({
        project: 'my-project',
        region: 'global',
        googleCredentials: JSON.stringify({ type: 'external_account' }),
      })
    ).toThrow('Only a service account key');
    expect(() =>
      vertexLoginCredential({
        project: 'my-project',
        region: 'global',
        googleCredentials: JSON.stringify({ type: 'authorized_user', client_id: 'a' }),
      })
    ).toThrow('missing client_secret, refresh_token');
  });
});

const signIn = JSON.stringify({
  type: 'authorized_user',
  client_id: 'a',
  client_secret: 'b',
  refresh_token: 'c',
});

describe('googleCredentialsAs', () => {
  it('takes a service account key as a key, and a Google sign-in as the person’s own', () => {
    expect(googleCredentialsAs(key, 'key')).toEqual(JSON.parse(key));
    expect(googleCredentialsAs(signIn, 'own')).toEqual(JSON.parse(signIn));
  });

  it('refuses each given as the other, saying which to choose', () => {
    expect(() => googleCredentialsAs(signIn, 'key')).toThrow(
      'This is a Google sign-in, not a service account key. Choose Your Google Cloud sign-in to give it.'
    );
    expect(() => googleCredentialsAs(key, 'own')).toThrow(
      'This is a service account key, not your own Google sign-in. Choose Service account key to give it.'
    );
    expect(() => googleCredentialsAs('{', 'own')).toThrow('not JSON');
  });
});

describe('vertexFrom', () => {
  it('reads the person’s own sign-in on this computer where the app can, and takes its file in a browser', () => {
    expect(vertexFrom('key', true)).toBe('key');
    expect(vertexFrom('key', false)).toBe('key');
    expect(vertexFrom('own', true)).toBe('this-computer');
    expect(vertexFrom('own', false)).toBe('sign-in-file');
  });
});
