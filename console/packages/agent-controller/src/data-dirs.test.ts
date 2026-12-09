import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { chooseDataDir, type EnrolledDir, enrolledDataDirs, enrollTarget } from './data-dirs';
import { UsageError } from './errors';
import { dataLayout, deviceRoot, insideDataDir, WORKSPACE_DIRS } from './paths';
import { ControllerStore } from './store';

const base = '/state/agent-controller';
const inA: EnrolledDir = {
  dataDir: base,
  controllerId: 'controller-a',
  server: 'https://switch.example.com',
  workspace: { id: 'ws-a', name: 'Alpha' },
};
const inB: EnrolledDir = {
  dataDir: join(base, WORKSPACE_DIRS, 'ws-b'),
  controllerId: 'controller-b',
  server: 'https://switch.example.com',
  workspace: { id: 'ws-b', name: 'Beta' },
};

describe('enrollTarget', () => {
  it('uses the default folder while it holds no controller', () => {
    expect(
      enrollTarget(base, [], { controllerId: 'c', workspace: { id: 'ws-a', name: 'Alpha' } })
    ).toEqual({ dataDir: base, replaces: null });
    expect(enrollTarget(base, [inB], { controllerId: 'c', workspace: null })).toEqual({
      dataDir: base,
      replaces: null,
    });
  });

  it('puts another workspace beside the controller already there', () => {
    expect(
      enrollTarget(base, [inA], { controllerId: 'c', workspace: { id: 'ws-b', name: 'Beta' } })
    ).toEqual({ dataDir: join(base, WORKSPACE_DIRS, 'ws-b'), replaces: null });
  });

  it('names the folder after the controller when the server does not say its workspace', () => {
    expect(enrollTarget(base, [inA], { controllerId: 'controller-c', workspace: null })).toEqual({
      dataDir: join(base, WORKSPACE_DIRS, 'controller-c'),
      replaces: null,
    });
  });

  it('keeps a controller Switch took over in its own folder, workspace recorded or not', () => {
    const legacy = { ...inA, workspace: null };
    expect(
      enrollTarget(base, [legacy, inB], {
        controllerId: 'controller-a',
        workspace: { id: 'ws-a', name: 'Alpha' },
      })
    ).toEqual({ dataDir: base, replaces: null });
  });

  it('replaces another controller of the same workspace, and says so', () => {
    expect(
      enrollTarget(base, [inA, inB], {
        controllerId: 'controller-b2',
        workspace: { id: 'ws-b', name: 'Beta' },
      })
    ).toEqual({ dataDir: inB.dataDir, replaces: inB });
  });
});

describe('chooseDataDir', () => {
  it('uses the only controller, or the default folder with none', () => {
    expect(chooseDataDir(base, [], undefined)).toBe(base);
    expect(chooseDataDir(base, [inB], undefined)).toBe(inB.dataDir);
  });

  it('asks which workspace when there are several, listing them', () => {
    expect(() => chooseDataDir(base, [inA, inB], undefined)).toThrow(UsageError);
    expect(() => chooseDataDir(base, [inA, inB], undefined)).toThrow(/Alpha \(ws-a\)[\s\S]*Beta/);
  });

  it('picks a workspace by id or name, ignoring case', () => {
    expect(chooseDataDir(base, [inA, inB], 'ws-b')).toBe(inB.dataDir);
    expect(chooseDataDir(base, [inA, inB], 'alpha')).toBe(base);
    expect(() => chooseDataDir(base, [inA, inB], 'Gamma')).toThrow(/is in the workspace 'Gamma'/);
    expect(() =>
      chooseDataDir(base, [inA, { ...inB, workspace: { id: 'ws-c', name: 'Alpha' } }], 'Alpha')
    ).toThrow(/Name it by its id/);
  });
});

describe('deviceRoot', () => {
  it('is the default folder for each workspace folder, and any other folder itself', () => {
    expect(deviceRoot(inB.dataDir)).toBe(base);
    expect(deviceRoot(base)).toBe(base);
    expect(deviceRoot('/elsewhere/controller')).toBe('/elsewhere/controller');
  });
});

describe('insideDataDir', () => {
  it('counts the default folder and its other workspaces as the data directory of each', () => {
    expect(insideDataDir(inB.dataDir, base)).toBe(true);
    expect(insideDataDir(inB.dataDir, join(base, WORKSPACE_DIRS, 'ws-c'))).toBe(true);
    expect(insideDataDir(base, inB.dataDir)).toBe(true);
    expect(insideDataDir(inB.dataDir, join(base, 'workspaces', 'agent'))).toBe(false);
  });
});

describe('enrolledDataDirs', () => {
  let dir: string;
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'controller-data-dirs-'));
  });
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  function enrollIn(dataDir: string, controllerId: string, workspaceId: string | null): void {
    mkdirSync(dataDir, { recursive: true });
    const store = ControllerStore.open(dataLayout(dataDir).database);
    store.saveIdentity({
      controllerId,
      server: 'https://switch.example.com',
      name: 'box',
      enrolledAt: '2026-01-01T00:00:00.000Z',
    });
    store.saveWorkspace(workspaceId ? { id: workspaceId, name: workspaceId } : null);
    store.close();
  }

  it('finds the default folder first, then each workspace folder, leaving out revoked ones', async () => {
    enrollIn(dir, 'controller-a', null);
    enrollIn(join(dir, WORKSPACE_DIRS, 'ws-c'), 'controller-c', 'ws-c');
    enrollIn(join(dir, WORKSPACE_DIRS, 'ws-b'), 'controller-b', 'ws-b');
    enrollIn(join(dir, WORKSPACE_DIRS, 'ws-d'), 'controller-d', 'ws-d');
    const revoked = ControllerStore.open(dataLayout(join(dir, WORKSPACE_DIRS, 'ws-d')).database);
    revoked.markRevoked('2026-02-01T00:00:00.000Z');
    revoked.close();

    const found = await enrolledDataDirs(dir);
    expect(found.map((enrolled) => enrolled.controllerId)).toEqual([
      'controller-a',
      'controller-b',
      'controller-c',
    ]);
    expect(found[0]!.workspace).toBeNull();
    expect(found[1]!.workspace).toEqual({ id: 'ws-b', name: 'ws-b' });
  });

  it('finds nothing in a folder never enrolled', async () => {
    expect(await enrolledDataDirs(join(dir, 'missing'))).toEqual([]);
  });
});
