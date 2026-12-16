import { spawnSync } from 'node:child_process';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describeConformance, echoMcpServerSpec } from '../testing/index';
import { createMuseAdapter } from './muse-adapter';
import { museAuthFilePath } from './sign-in';

const USER_AUTH = museAuthFilePath(process.env);

/**
 * Isolated XDG config/data roots so the conformance suite never reads the
 * developer's own `settings.json` or pollutes their session store. Only
 * `auth.json` is copied across when present.
 */
function isolatedMuseEnv(): Record<string, string> {
  const root = mkdtempSync(join(tmpdir(), 'switch-muse-conformance-'));
  const configHome = join(root, 'config');
  const dataHome = join(root, 'data');
  mkdirSync(join(configHome, 'muse'), { recursive: true });
  mkdirSync(dataHome, { recursive: true });
  if (existsSync(USER_AUTH)) {
    copyFileSync(USER_AUTH, join(configHome, 'muse', 'auth.json'));
  }
  return {
    XDG_CONFIG_HOME: configHome,
    XDG_DATA_HOME: dataHome,
    MUSE_NO_AUTO_UPDATE: '1',
    ...(process.env.META_API_KEY ? { META_API_KEY: process.env.META_API_KEY } : {}),
  };
}

const museEnv = isolatedMuseEnv();

describeConformance('muse', {
  createAdapter: async () => createMuseAdapter(),
  unavailableReason: async () => {
    const probe = spawnSync('muse', ['--version'], {
      encoding: 'utf8',
      env: { ...process.env, MUSE_NO_AUTO_UPDATE: '1' },
    });
    if (probe.error || probe.status !== 0) return 'the muse binary is not on PATH';
    const hasAuthFile = existsSync(join(museEnv.XDG_CONFIG_HOME!, 'muse', 'auth.json'));
    if (!hasAuthFile && !process.env.META_API_KEY) {
      return `no muse login found at ${USER_AUTH} and META_API_KEY is unset; run \`muse login\``;
    }
    return null;
  },
  env: museEnv,
  mcpServers: { switch_echo: echoMcpServerSpec() },
});
