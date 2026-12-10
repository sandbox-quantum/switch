import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  chooseDataDir,
  controllerFlags,
  type EnrolledDir,
  enrolledDataDirs,
  enrollTarget,
  workspaceArgument,
} from './data-dirs';
import { shellQuoted } from './device-policy';
import { UsageError } from './errors';
import { dataLayout, deviceRoot, insideDataDir, WORKSPACE_DIRS } from './paths';
import { ControllerStore } from './store';

const base = resolve('/state/agent-controller');
const inA: EnrolledDir = {
  dataDir: base,
  controllerId: 'controller-a',
  server: 'https://switch.example.com',
  workspace: { id: 'ws-a', name: 'Alpha' },
  revoked: false,
};
const inB: EnrolledDir = {
  dataDir: join(base, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-b'),
  controllerId: 'controller-b',
  server: 'https://switch.example.com',
  workspace: { id: 'ws-b', name: 'Beta' },
  revoked: false,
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

  it('puts a new controller in place of a revoked one the data directory holds itself', () => {
    const revokedRoot = { ...inA, workspace: null, revoked: true };
    expect(
      enrollTarget(base, [revokedRoot, inB], {
        server: 'https://switch.example.com',
        controllerId: 'controller-c',
        workspace: { id: 'ws-c', name: 'Gamma' },
      })
    ).toEqual({ dataDir: base, replaces: revokedRoot });
    expect(
      enrollTarget(base, [revokedRoot], {
        server: 'https://staging.example.com',
        controllerId: 'controller-s',
        workspace: { id: 'ws-c', name: 'Gamma' },
      }).dataDir
    ).toBe(join(base, WORKSPACE_DIRS, 'staging.example.com', 'workspace-ws-c'));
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
  const inC: EnrolledDir = {
    dataDir: join(base, WORKSPACE_DIRS, 'staging.example.com', 'workspace-ws-b'),
    controllerId: 'controller-c',
    server: 'https://staging.example.com',
    workspace: { id: 'ws-b', name: 'Beta' },
    revoked: false,
  };

  it('uses the root controller, else the only one, else the data directory', () => {
    expect(chooseDataDir(base, [], undefined)).toBe(base);
    expect(chooseDataDir(base, [inB], undefined)).toBe(inB.dataDir);
    expect(chooseDataDir(base, [inA, inB], undefined)).toBe(base);
  });

  it('asks which workspace when there are several and no root controller, listing them', () => {
    expect(() => chooseDataDir(base, [inB, inC], undefined)).toThrow(UsageError);
    expect(() => chooseDataDir(base, [inB, inC], undefined)).toThrow(
      /--workspace switch\.example\.com\/ws-b \(Beta\)[\s\S]*--workspace staging\.example\.com\/ws-b/
    );
  });

  it('takes a workspace by id or name, ignoring case, optionally after its server', () => {
    expect(chooseDataDir(base, [inA, inB], 'ws-b')).toBe(inB.dataDir);
    expect(chooseDataDir(base, [inA, inB], 'alpha')).toBe(base);
    expect(chooseDataDir(base, [inA, inB, inC], 'staging.example.com/ws-b')).toBe(inC.dataDir);
    expect(chooseDataDir(base, [inA, inB, inC], 'Switch.Example.com/beta')).toBe(inB.dataDir);
  });

  it('keeps to a root controller that was revoked, and finds a revoked one on its own', () => {
    const revokedRoot = { ...inA, revoked: true };
    expect(chooseDataDir(base, [revokedRoot, inB], undefined)).toBe(base);
    const revokedB = { ...inB, revoked: true };
    expect(chooseDataDir(base, [revokedB], undefined)).toBe(inB.dataDir);
    expect(chooseDataDir(base, [revokedB, inC], undefined)).toBe(inC.dataDir);
    expect(chooseDataDir(base, [revokedB], 'beta')).toBe(inB.dataDir);
    expect(chooseDataDir(base, [revokedB, inC], 'beta')).toBe(inC.dataDir);
  });

  it('refuses a value naming no controller or several, never falling back', () => {
    expect(() => chooseDataDir(base, [inA, inB], 'Gamma')).toThrow(/is in the workspace 'Gamma'/);
    expect(() => chooseDataDir(base, [inA, inB], 'other.example.com/ws-b')).toThrow(UsageError);
    expect(() => chooseDataDir(base, [inA, inB, inC], 'Beta')).toThrow(
      /names more than one controller/
    );
  });
});

describe('workspaceArgument', () => {
  it('names the server and the workspace id, or nothing without a workspace', () => {
    expect(workspaceArgument(inB)).toBe('switch.example.com/ws-b');
    expect(workspaceArgument({ ...inB, workspace: null })).toBeNull();
  });
});

describe('deviceRoot', () => {
  it('is the default folder for each workspace folder, and any other folder itself', () => {
    expect(deviceRoot(inB.dataDir)).toBe(base);
    expect(deviceRoot(base)).toBe(base);
    expect(deviceRoot(resolve('/elsewhere/controller'))).toBe(resolve('/elsewhere/controller'));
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
    store.saveWorkspace(workspaceId ? { id: workspaceId, name: workspaceId } : null, true);
    store.close();
  }

  it('finds the default folder first, then each workspace folder, revoked ones marked', async () => {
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
      'controller-d',
    ]);
    expect(found.map((enrolled) => enrolled.revoked)).toEqual([false, false, false, true]);
    expect(found[0]!.workspace).toBeNull();
    expect(found[1]!.workspace).toEqual({ id: 'ws-b', name: 'ws-b' });
  });

  it('names a controller to run again by its data directory and workspace, or by its folder', () => {
    const named = join(dir, WORKSPACE_DIRS, 'switch.example.com', 'workspace-ws-b');
    enrollIn(named, 'controller-b', 'ws-b');
    expect(controllerFlags(named)).toBe(
      ` --data-dir ${shellQuoted(dir)} --workspace ${shellQuoted('switch.example.com/ws-b')}`
    );
    enrollIn(dir, 'controller-a', null);
    expect(controllerFlags(dir)).toBe(` --data-dir ${shellQuoted(dir)}`);
  });

  it('finds nothing in a folder never enrolled', async () => {
    expect(await enrolledDataDirs(join(dir, 'missing'))).toEqual([]);
  });
});
