import { describe, expect, it } from 'vitest';
import { sessionHostProxyEnv, takeSessionHostProxyEnv } from './session-host-proxy';

const PROXY = 'http://box:secret@proxy.test:3128';

describe('sessionHostProxyEnv', () => {
  it('adds the setting and its marker when a proxy is set', () => {
    for (const env of [{ HTTPS_PROXY: PROXY }, { https_proxy: PROXY }])
      expect(sessionHostProxyEnv(env)).toEqual({
        NODE_USE_ENV_PROXY: '1',
        SWITCH_SESSION_HOST_ENV_PROXY: '1',
      });
  });

  it('adds nothing without a proxy, or when the setting is already given', () => {
    expect(sessionHostProxyEnv({})).toEqual({});
    expect(sessionHostProxyEnv({ HTTPS_PROXY: PROXY, NODE_USE_ENV_PROXY: '0' })).toEqual({});
  });
});

describe('takeSessionHostProxyEnv', () => {
  it('takes out what the launcher added, so the host passes none of it on', () => {
    const env: NodeJS.ProcessEnv = {
      HTTPS_PROXY: PROXY,
      ...sessionHostProxyEnv({ HTTPS_PROXY: PROXY }),
    };
    takeSessionHostProxyEnv(env);
    expect(env).toEqual({ HTTPS_PROXY: PROXY });
  });

  it('leaves a setting the box was given itself', () => {
    const env: NodeJS.ProcessEnv = { HTTPS_PROXY: PROXY, NODE_USE_ENV_PROXY: '1' };
    takeSessionHostProxyEnv(env);
    expect(env).toEqual({ HTTPS_PROXY: PROXY, NODE_USE_ENV_PROXY: '1' });
  });
});
