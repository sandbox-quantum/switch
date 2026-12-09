import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { chooseDataDir, type EnrolledDir, enrolledDataDirs, enrollTarget } from './data-dirs';
import { UsageError } from './errors';
import { dataLayout, deviceRoot, insideDataDir, LAYOUT_FILE, WORKSPACE_DIRS } from './paths';
import { ControllerStore } from './store';

const base = '/state/agent-controller';
const inA: EnrolledDir = {
  dataDir: base,
  controllerId: 'controller-a',
  server: 'https://switch.example.com',
  workspace: { id: 'ws-a', name: 'Alpha' },
};
const inB: EnrolledDir = {
  dataDir: join(base, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-b'),
  controllerId: 'controller-b',
  server: 'https://switch.example.com',
  workspace: { id: 'ws-b', name: 'Beta' },
};

describe('enrollTarget', () => {
  it('gives each workspace a folder of its own, a fresh data directory too', () => {
    expect(
      enrollTarget(base, [], {
        server: 'https://switch.example.com',
        controllerId: 'c',
        workspace: { id: 'ws-a', name: 'Alpha' },
      })
    ).toEqual({
      dataDir: join(base, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-a'),
      replaces: null,
    });
    expect(
      enrollTarget(base, [inA], {
        server: 'https://switch.example.com',
        controllerId: 'c',
        workspace: { id: 'ws-b', name: 'Beta' },
      })
    ).toEqual({
      dataDir: join(base, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-b'),
      replaces: null,
    });
  });

  it('names the folder after the controller when the server does not say its workspace', () => {
    expect(
      enrollTarget(base, [inA], {
        server: 'https://switch.example.com',
        controllerId: 'controller-c',
        workspace: null,
      })
    ).toEqual({
      dataDir: join(base, WORKSPACE_DIRS, 'switch.example.com', 'controller-controller-c'),
      replaces: null,
    });
  });

  it('keeps a controller Switch took over where it is, the data directory itself included', () => {
    const legacy = { ...inA, workspace: null };
    expect(
      enrollTarget(base, [legacy, inB], {
        server: 'https://switch.example.com',
        controllerId: 'controller-a',
        workspace: { id: 'ws-a', name: 'Alpha' },
      })
    ).toEqual({ dataDir: base, replaces: null });
  });

  it('keeps a workspace of the same id on another server apart', () => {
    expect(
      enrollTarget(base, [inA, inB], {
        server: 'https://staging.example.com',
        controllerId: 'controller-s',
        workspace: { id: 'ws-b', name: 'Beta' },
      })
    ).toEqual({
      dataDir: join(base, WORKSPACE_DIRS, 'staging.example.com', 'workspace-ws-b'),
      replaces: null,
    });
  });

  it('replaces another controller of the same workspace, and says so', () => {
    expect(
      enrollTarget(base, [inA, inB], {
        server: 'https://switch.example.com',
        controllerId: 'controller-b2',
        workspace: { id: 'ws-b', name: 'Beta' },
      })
    ).toEqual({ dataDir: inB.dataDir, replaces: inB });
  });
});

describe('chooseDataDir', () => {
  const unnamed = { workspace: undefined, named: false };

  it('uses the only controller, or the data directory with none', () => {
    expect(chooseDataDir(base, [], unnamed)).toBe(base);
    expect(chooseDataDir(base, [inB], unnamed)).toBe(inB.dataDir);
  });

  it('asks which workspace when there are several, listing them', () => {
    expect(() => chooseDataDir(base, [inA, inB], unnamed)).toThrow(UsageError);
    expect(() => chooseDataDir(base, [inA, inB], unnamed)).toThrow(/Alpha \(ws-a\)[\s\S]*Beta/);
  });

  it('takes a named folder holding a controller as that controller, as a service names it', () => {
    expect(chooseDataDir(base, [inA, inB], { workspace: undefined, named: true })).toBe(base);
  });

  it('picks a workspace by id or name, ignoring case', () => {
    expect(chooseDataDir(base, [inA, inB], { workspace: 'ws-b', named: false })).toBe(inB.dataDir);
    expect(chooseDataDir(base, [inA, inB], { workspace: 'alpha', named: true })).toBe(base);
    expect(() => chooseDataDir(base, [inA, inB], { workspace: 'Gamma', named: false })).toThrow(
      /is in the workspace 'Gamma'/
    );
    expect(() =>
      chooseDataDir(base, [inA, { ...inB, workspace: { id: 'ws-c', name: 'Alpha' } }], {
        workspace: 'Alpha',
        named: false,
      })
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
    expect(
      insideDataDir(inB.dataDir, join(base, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-c'))
    ).toBe(true);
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
    enrollIn(
      join(dir, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-c'),
      'controller-c',
      'ws-c'
    );
    enrollIn(
      join(dir, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-b'),
      'controller-b',
      'ws-b'
    );
    enrollIn(
      join(dir, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-d'),
      'controller-d',
      'ws-d'
    );
    const revoked = ControllerStore.open(
      dataLayout(join(dir, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-d')).database
    );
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

  it('refuses a data directory a newer controller laid out', async () => {
    writeFileSync(join(dir, LAYOUT_FILE), JSON.stringify({ version: 3 }));
    await expect(enrolledDataDirs(dir)).rejects.toThrow(/newer controller/);
    writeFileSync(join(dir, LAYOUT_FILE), JSON.stringify({ version: 2 }));
    expect(await enrolledDataDirs(dir)).toEqual([]);
  });

  it('finds nothing in a folder never enrolled', async () => {
    expect(await enrolledDataDirs(join(dir, 'missing'))).toEqual([]);
  });
});
