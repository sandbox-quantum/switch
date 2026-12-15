import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  codexKeyringReaderEnvironment,
  ENVIRONMENT_CREDENTIAL,
  loadCredentialEnvironment,
} from './agent-env';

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

describe('loadCredentialEnvironment', () => {
  const made: string[] = [];
  afterEach(() => {
    for (const dir of made.splice(0)) rmSync(dir, { recursive: true, force: true });
  });
  const credentials = (contents: Record<string, string> | null): string => {
    const dir = mkdtempSync(join(tmpdir(), 'switch-credentials-'));
    made.push(dir);
    if (contents) writeFileSync(join(dir, ENVIRONMENT_CREDENTIAL), JSON.stringify(contents));
    return dir;
  };

  it('sets the provider variables the unit hands over, and nothing else', async () => {
    const env: NodeJS.ProcessEnv = {
      CREDENTIALS_DIRECTORY: credentials({
        HTTPS_PROXY: 'http://proxy.example.com:3128',
        ANTHROPIC_API_KEY: 'sk-placeholder',
        LD_PRELOAD: '/tmp/x.so',
        PATH: '/tmp/evil',
      }),
      PATH: '/usr/bin',
    };
    await loadCredentialEnvironment(env);
    expect(env.HTTPS_PROXY).toBe('http://proxy.example.com:3128');
    expect(env.ANTHROPIC_API_KEY).toBe('sk-placeholder');
    expect(env.LD_PRELOAD).toBeUndefined();
    expect(env.PATH).toBe('/usr/bin');
  });

  it('does nothing outside a unit, or when the unit hands over none', async () => {
    const outside: NodeJS.ProcessEnv = { PATH: '/usr/bin' };
    await loadCredentialEnvironment(outside);
    expect(outside).toEqual({ PATH: '/usr/bin' });
    const none: NodeJS.ProcessEnv = { CREDENTIALS_DIRECTORY: credentials(null) };
    await loadCredentialEnvironment(none);
    expect(Object.keys(none)).toEqual(['CREDENTIALS_DIRECTORY']);
  });
});
