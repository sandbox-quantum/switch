import { afterEach, describe, expect, it, vi } from 'vitest';
import { codexKeyringReaderEnvironment, EXECUTION_INHERIT_ENV } from './agent-env';
import { executionEnvironment } from './shared-config';

afterEach(() => vi.unstubAllEnvs());

describe('Claude Code through Vertex behind an AI gateway', () => {
  const gateway = {
    CLAUDE_CODE_USE_VERTEX: '1',
    ANTHROPIC_VERTEX_BASE_URL: 'https://gateway.example.com/v1/vertex',
    ANTHROPIC_VERTEX_PROJECT_ID: 'example-project',
    CLOUD_ML_REGION: 'us-east5',
    CLAUDE_CODE_SKIP_VERTEX_AUTH: '1',
    ANTHROPIC_CUSTOM_HEADERS: 'cf-aig-authorization: Bearer placeholder-gateway-token',
    NODE_EXTRA_CA_CERTS: '/etc/ssl/certs/gateway-ca.pem',
  };

  it('reaches a session from the host environment, the gateway header included', async () => {
    for (const [name, value] of Object.entries(gateway)) vi.stubEnv(name, value);
    const env = await executionEnvironment(process.cwd(), {}, undefined, [
      ...EXECUTION_INHERIT_ENV,
    ]);
    expect(env).toMatchObject(gateway);
  });
});

describe('codexKeyringReaderEnvironment', () => {
  const session = {
    PATH: '/usr/bin',
    HOME: '/home/user',
    CODEX_HOME: '/sessions/home',
    OPENAI_API_KEY: 'session-only',
    SWITCH_SERVICE_BEARER: 'session-only',
    GH_TOKEN: 'session-only',
  };

  it('gives the reader the basics and the host’s session bus, and none of the session’s credentials', () => {
    expect(
      codexKeyringReaderEnvironment(
        session,
        { DBUS_SESSION_BUS_ADDRESS: 'unix:path=/run/user/1000/bus', SECRET: 'host-only' },
        'linux'
      )
    ).toEqual({
      PATH: '/usr/bin',
      HOME: '/home/user',
      DBUS_SESSION_BUS_ADDRESS: 'unix:path=/run/user/1000/bus',
    });
  });

  it('prefers a session bus the session already names', () => {
    expect(
      codexKeyringReaderEnvironment(
        { ...session, XDG_RUNTIME_DIR: '/run/user/1000' },
        { XDG_RUNTIME_DIR: '/run/user/other' },
        'linux'
      ).XDG_RUNTIME_DIR
    ).toBe('/run/user/1000');
  });

  it('matches names without regard to case on Windows only', () => {
    const windows = { Path: 'C:\\bin', SystemRoot: 'C:\\Windows', Switch_Service_Bearer: 'x' };
    expect(codexKeyringReaderEnvironment(windows, {}, 'win32')).toEqual({
      Path: 'C:\\bin',
      SystemRoot: 'C:\\Windows',
    });
    expect(codexKeyringReaderEnvironment(windows, {}, 'linux')).toEqual({});
  });
});
