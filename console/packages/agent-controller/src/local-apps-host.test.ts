import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  LOCAL_APPS_CONFIG_FILENAME,
  LOCAL_APPS_ENABLED_ENV,
  maybeStartControllerLocalApps,
} from './local-apps-host';
import { LOCAL_APPS_MCP_FILE_ENV } from './local-apps-mcp';
import type { Logger } from './log';

function makeLogger(): Logger {
  return {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  };
}

describe('maybeStartControllerLocalApps', () => {
  const cleanups: (() => Promise<void>)[] = [];

  afterEach(async () => {
    for (const fn of cleanups.splice(0).reverse()) {
      await fn();
    }
  });

  it('returns null when disabled and no config file exists', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'switch-ctrl-local-apps-'));
    cleanups.push(() => rm(dir, { recursive: true, force: true }));

    const handle = await maybeStartControllerLocalApps({
      dataDir: dir,
      log: makeLogger(),
      env: {},
    });
    expect(handle).toBeNull();
  });

  it('skips headless host when embedded Console sets SWITCH_LOCAL_APPS_MCP_FILE', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'switch-ctrl-local-apps-'));
    cleanups.push(() => rm(dir, { recursive: true, force: true }));

    const handle = await maybeStartControllerLocalApps({
      dataDir: dir,
      log: makeLogger(),
      env: {
        [LOCAL_APPS_ENABLED_ENV]: '1',
        [LOCAL_APPS_MCP_FILE_ENV]: join(dir, 'local-apps-mcp.json'),
      },
    });
    expect(handle).toBeNull();
  });

  it('starts LocalAppsHost from local-apps.json and serves configured agent MCP bundles', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'switch-ctrl-local-apps-'));
    cleanups.push(() => rm(dir, { recursive: true, force: true }));

    await writeFile(
      join(dir, LOCAL_APPS_CONFIG_FILENAME),
      JSON.stringify({
        enabled: true,
        unattended: true,
        agents: { 'studio-blender': { apps: ['blender'] } },
      }),
      'utf8'
    );

    const handle = await maybeStartControllerLocalApps({
      dataDir: dir,
      log: makeLogger(),
      env: {},
    });
    expect(handle).not.toBeNull();
    cleanups.push(() => handle!.stop());

    expect(handle!.host.getStatus().running).toBe(true);
    const servers = await handle!.getMcpServers('studio-blender');
    expect(servers).toBeDefined();
    expect(Object.keys(servers!.mcpServers).length).toBeGreaterThan(0);
  });
});
