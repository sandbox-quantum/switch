import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  userData: '',
  localAppsEnabled: false,
}));

vi.mock('electron', () => ({
  app: {
    getPath: (name: string) => {
      if (name === 'userData') return state.userData;
      throw new Error(`Unexpected app.getPath(${name})`);
    },
    getAppPath: () => state.userData,
    isPackaged: false,
  },
  dialog: {
    showMessageBox: vi.fn(),
  },
}));

vi.mock('@main/app/window', () => ({
  getMainWindow: () => null,
}));

vi.mock('@main/lib/logger', () => ({
  log: {
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
    debug: vi.fn(),
  },
}));

vi.mock('@main/core/feature-flags/feature-flags', () => ({
  featureFlagsService: {
    anyEnabled: (key: string) => key === 'local_apps' && state.localAppsEnabled,
  },
}));

import { LOCAL_APPS_DISABLED_ERROR, localAppsController } from './controller';
import { LocalAppsService } from './service';

let tempDir: string;

beforeEach(async () => {
  tempDir = await mkdtemp(join(tmpdir(), 'switch-local-apps-gating-'));
  state.userData = tempDir;
  state.localAppsEnabled = false;
});

afterEach(async () => {
  await rm(tempDir, { recursive: true, force: true });
});

describe('localAppsController feature flag gating', () => {
  it('refuses mutating, discovery, and install RPCs when local_apps is off', async () => {
    const calls = [
      () =>
        localAppsController.pinInstance({
          agentId: 'a1',
          app: 'blender',
          instanceId: 'i1',
        }),
      () => localAppsController.setGlobalMode({ safetyClass: 'read', mode: 'ask' }),
      () => localAppsController.setGlobalPolicy({ read: 'ask' }),
      () =>
        localAppsController.setAppOverride({
          app: 'blender',
          safetyClass: 'read',
          mode: 'ask',
        }),
      () =>
        localAppsController.setAgentOverride({
          agentId: 'a1',
          safetyClass: 'read',
          mode: 'ask',
        }),
      () =>
        localAppsController.configureAgentLocalApps({
          agentId: 'a1',
          entries: [{ app: 'blender' }],
        }),
      () => localAppsController.discoverBlender([]),
      () =>
        localAppsController.installBlenderBridge({
          addonsDir: join(tempDir, 'addons'),
        }),
      () => localAppsController.uninstallBlenderBridge(join(tempDir, 'addons')),
      () => localAppsController.discoverUnrealEngines(),
      () => localAppsController.inspectUnrealProject(join(tempDir, 'MyGame.uproject')),
      () => localAppsController.pickUnrealProject(),
      () =>
        localAppsController.installUnrealBridge({
          uprojectPath: join(tempDir, 'MyGame.uproject'),
        }),
      () => localAppsController.uninstallUnrealBridge(join(tempDir, 'MyGame.uproject')),
    ];

    for (const invoke of calls) {
      const res = await invoke();
      expect(res).toEqual({ success: false, error: LOCAL_APPS_DISABLED_ERROR });
    }
  });

  it('keeps read-only snapshot RPCs safe while stopped', () => {
    expect(localAppsController.status()).toEqual({
      success: true,
      data: {
        running: false,
        port: null,
        discoveryFilePath: null,
        instanceCount: 0,
      },
    });
    expect(localAppsController.listInstances()).toEqual({ success: true, data: [] });
    expect(localAppsController.listPins()).toEqual({ success: true, data: [] });
    expect(localAppsController.getPolicy().success).toBe(true);
  });

  it('delegates gated RPCs when local_apps is enabled', async () => {
    state.localAppsEnabled = true;
    const res = await localAppsController.setGlobalMode({ safetyClass: 'file_io', mode: 'auto' });
    expect(res.success).toBe(true);
    if (res.success) {
      expect(res.data.global.file_io).toBe('auto');
    }
    const reset = await localAppsController.setGlobalMode({ safetyClass: 'file_io', mode: 'ask' });
    expect(reset.success).toBe(true);
  });
});

describe('LocalAppsService lifecycle gating', () => {
  it('cleans up stale discovery files without starting the broker', async () => {
    const brokerFile = join(tempDir, 'local-broker.json');
    const managedFile = join(tempDir, 'agent-controller', 'local-apps-mcp.json');
    await mkdir(join(tempDir, 'agent-controller'), { recursive: true });
    await writeFile(brokerFile, '{"port":12345}', 'utf8');
    await writeFile(managedFile, '{"version":1}', 'utf8');

    const svc = new LocalAppsService();
    await svc.cleanupStaleDiscovery();

    expect(existsSync(brokerFile)).toBe(false);
    expect(existsSync(managedFile)).toBe(false);
    expect(svc.getStatus().running).toBe(false);
  });

  it('starts when enabled, stays stopped when disabled, and removes discovery files on stop', async () => {
    const brokerFile = join(tempDir, 'local-broker.json');
    const managedFile = join(tempDir, 'agent-controller', 'local-apps-mcp.json');
    const svc = new LocalAppsService();

    await svc.setEnabled(false);
    expect(svc.getStatus().running).toBe(false);
    expect(existsSync(brokerFile)).toBe(false);

    await svc.setEnabled(true);
    expect(svc.getStatus().running).toBe(true);
    expect(existsSync(brokerFile)).toBe(true);
    expect(existsSync(managedFile)).toBe(true);

    await svc.setEnabled(false);
    expect(svc.getStatus().running).toBe(false);
    expect(existsSync(brokerFile)).toBe(false);
    expect(existsSync(managedFile)).toBe(false);
  });
});
