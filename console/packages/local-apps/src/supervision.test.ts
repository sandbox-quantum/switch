import { EventEmitter } from 'node:events';
import { describe, expect, it, vi } from 'vitest';
import {
  HeadlessBlenderWorkerManager,
  type SpawnedProcess,
  SupervisedUnrealEditorManager,
} from './supervision';

class FakeProc extends EventEmitter implements SpawnedProcess {
  killed = false;
  constructor(public readonly pid: number) {
    super();
  }
  kill(): boolean {
    this.killed = true;
    this.emit('exit', 0, 'SIGTERM');
    return true;
  }
  crash(): void {
    this.emit('exit', 1, null);
  }
}

describe('HeadlessBlenderWorkerManager', () => {
  it('spawns on demand, reuses active worker, and reaps after idle timeout', () => {
    vi.useFakeTimers();
    try {
      let nextPid = 100;
      const procs: FakeProc[] = [];
      const mgr = new HeadlessBlenderWorkerManager({
        spawner: () => {
          const p = new FakeProc(nextPid++);
          procs.push(p);
          return p;
        },
      });

      const first = mgr.ensureWorker({
        blenderExecutable: '/usr/bin/blender',
        blendPath: '/proj/hero.blend',
        bootstrapScriptPath: '/bootstrap.py',
        idleTimeoutMs: 1_000,
      });
      expect(first.reused).toBe(false);

      const second = mgr.ensureWorker({
        blenderExecutable: '/usr/bin/blender',
        blendPath: '/proj/hero.blend',
        bootstrapScriptPath: '/bootstrap.py',
        idleTimeoutMs: 1_000,
      });
      expect(second.reused).toBe(true);
      expect(procs).toHaveLength(1);

      vi.advanceTimersByTime(1_000);
      expect(procs[0]?.killed).toBe(true);
      expect(mgr.activeBlendPaths()).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('SupervisedUnrealEditorManager', () => {
  it('auto-restarts a crashed warm editor and stops cleanly on shutdown', () => {
    vi.useFakeTimers();
    try {
      let nextPid = 200;
      const procs: FakeProc[] = [];
      const mgr = new SupervisedUnrealEditorManager({
        spawner: () => {
          const p = new FakeProc(nextPid++);
          procs.push(p);
          return p;
        },
      });

      mgr.startProject({
        editorExecutable: '/opt/UE/UnrealEditor',
        uprojectPath: '/proj/Game.uproject',
        restartDelayMs: 500,
        maxRestarts: 3,
      });
      expect(procs).toHaveLength(1);

      procs[0]!.crash();
      vi.advanceTimersByTime(500);
      expect(procs).toHaveLength(2);

      mgr.stopAll();
      expect(procs[1]?.killed).toBe(true);
      expect(mgr.isManaged('/proj/Game.uproject')).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('handles spawn error events without crashing and cleans up stale entries', () => {
    const errors: unknown[] = [];
    const blenderProc = new FakeProc(301);
    const blenderMgr = new HeadlessBlenderWorkerManager({ spawner: () => blenderProc });
    blenderMgr.on('worker_error', (e) => errors.push(e));
    blenderMgr.ensureWorker({
      blenderExecutable: '/missing/blender',
      blendPath: '/proj/missing.blend',
      bootstrapScriptPath: '/bootstrap.py',
    });
    blenderProc.emit('error', new Error('ENOENT'));
    expect(blenderMgr.activeBlendPaths()).toEqual([]);
    expect(errors).toHaveLength(1);

    const ueProc = new FakeProc(302);
    const ueMgr = new SupervisedUnrealEditorManager({ spawner: () => ueProc });
    ueMgr.on('editor_error', (e) => errors.push(e));
    ueMgr.startProject({
      editorExecutable: '/missing/UnrealEditor',
      uprojectPath: '/proj/Missing.uproject',
    });
    ueProc.emit('error', new Error('ENOENT'));
    expect(ueMgr.isManaged('/proj/Missing.uproject')).toBe(false);
    expect(errors).toHaveLength(2);
  });
});
