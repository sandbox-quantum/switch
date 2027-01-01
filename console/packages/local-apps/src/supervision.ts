import { type ChildProcess, spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';

export interface SpawnedProcess {
  readonly pid?: number;
  kill(signal?: NodeJS.Signals | number): boolean;
  on(event: 'exit', listener: (code: number | null, signal: NodeJS.Signals | null) => void): this;
  on(event: 'error', listener: (err: Error) => void): this;
}

export type ProcessSpawner = (
  command: string,
  args: readonly string[],
  options?: { cwd?: string; env?: NodeJS.ProcessEnv }
) => SpawnedProcess;

const defaultSpawn: ProcessSpawner = (command, args, options) =>
  spawn(command, [...args], {
    cwd: options?.cwd,
    env: options?.env,
    stdio: 'ignore',
  }) as ChildProcess;

export interface BlenderWorkerSpec {
  blenderExecutable: string;
  blendPath: string;
  bootstrapScriptPath: string;
  idleTimeoutMs?: number;
  env?: NodeJS.ProcessEnv;
}

interface ManagedBlenderWorker {
  blendPath: string;
  proc: SpawnedProcess;
  lastUsedAt: number;
  idleTimer: ReturnType<typeof setTimeout>;
  idleTimeoutMs: number;
}

/**
 * On-demand headless `blender --background` worker manager per `.blend` file.
 * Reuses a warm worker while active and reaps it after `idleTimeoutMs`.
 */
export class HeadlessBlenderWorkerManager extends EventEmitter {
  private readonly workers = new Map<string, ManagedBlenderWorker>();
  private readonly spawner: ProcessSpawner;

  constructor(options?: { spawner?: ProcessSpawner }) {
    super();
    this.spawner = options?.spawner ?? defaultSpawn;
  }

  ensureWorker(spec: BlenderWorkerSpec): { blendPath: string; pid?: number; reused: boolean } {
    const existing = this.workers.get(spec.blendPath);
    if (existing) {
      this.touch(spec.blendPath);
      return { blendPath: spec.blendPath, pid: existing.proc.pid, reused: true };
    }

    const idleTimeoutMs = spec.idleTimeoutMs ?? 5 * 60_000;
    const args = ['--background', spec.blendPath, '--python', spec.bootstrapScriptPath];
    const proc = this.spawner(spec.blenderExecutable, args, { env: spec.env });

    const entry: ManagedBlenderWorker = {
      blendPath: spec.blendPath,
      proc,
      lastUsedAt: Date.now(),
      idleTimeoutMs,
      idleTimer: setTimeout(() => {
        this.stopWorker(spec.blendPath);
      }, idleTimeoutMs),
    };
    this.workers.set(spec.blendPath, entry);

    proc.on('error', (error) => {
      const cur = this.workers.get(spec.blendPath);
      if (cur && cur.proc === proc) {
        clearTimeout(cur.idleTimer);
        this.workers.delete(spec.blendPath);
      }
      this.emit('worker_error', { blendPath: spec.blendPath, error });
    });

    proc.on('exit', (code, signal) => {
      const cur = this.workers.get(spec.blendPath);
      if (cur && cur.proc === proc) {
        clearTimeout(cur.idleTimer);
        this.workers.delete(spec.blendPath);
      }
      this.emit('worker_exited', { blendPath: spec.blendPath, code, signal });
    });

    return { blendPath: spec.blendPath, pid: proc.pid, reused: false };
  }

  touch(blendPath: string): void {
    const entry = this.workers.get(blendPath);
    if (!entry) return;
    entry.lastUsedAt = Date.now();
    clearTimeout(entry.idleTimer);
    entry.idleTimer = setTimeout(() => {
      this.stopWorker(blendPath);
    }, entry.idleTimeoutMs);
  }

  stopWorker(blendPath: string): void {
    const entry = this.workers.get(blendPath);
    if (!entry) return;
    clearTimeout(entry.idleTimer);
    this.workers.delete(blendPath);
    entry.proc.kill('SIGTERM');
  }

  activeBlendPaths(): string[] {
    return Array.from(this.workers.keys());
  }

  stopAll(): void {
    for (const blendPath of Array.from(this.workers.keys())) {
      this.stopWorker(blendPath);
    }
  }
}

export interface UnrealSupervisorSpec {
  editorExecutable: string;
  uprojectPath: string;
  extraArgs?: readonly string[];
  env?: NodeJS.ProcessEnv;
  restartDelayMs?: number;
  maxRestarts?: number;
}

interface SupervisedUnrealEntry {
  spec: UnrealSupervisorSpec;
  proc: SpawnedProcess | null;
  stopping: boolean;
  restarts: number;
  restartTimer: ReturnType<typeof setTimeout> | null;
}

/**
 * Supervised warm persistent Unreal Editor lifecycle per `.uproject`, with
 * bounded crash auto-restart and clean shutdown.
 */
export class SupervisedUnrealEditorManager extends EventEmitter {
  private readonly entries = new Map<string, SupervisedUnrealEntry>();
  private readonly spawner: ProcessSpawner;

  constructor(options?: { spawner?: ProcessSpawner }) {
    super();
    this.spawner = options?.spawner ?? defaultSpawn;
  }

  startProject(spec: UnrealSupervisorSpec): void {
    if (this.entries.has(spec.uprojectPath)) return;
    const entry: SupervisedUnrealEntry = {
      spec,
      proc: null,
      stopping: false,
      restarts: 0,
      restartTimer: null,
    };
    this.entries.set(spec.uprojectPath, entry);
    this.launch(entry);
  }

  private launch(entry: SupervisedUnrealEntry): void {
    if (entry.stopping) return;
    const args = [entry.spec.uprojectPath, ...(entry.spec.extraArgs ?? [])];
    const proc = this.spawner(entry.spec.editorExecutable, args, { env: entry.spec.env });
    entry.proc = proc;
    this.emit('editor_started', {
      uprojectPath: entry.spec.uprojectPath,
      pid: proc.pid,
      restarts: entry.restarts,
    });

    proc.on('error', (error) => {
      if (entry.proc === proc) {
        entry.proc = null;
      }
      if (entry.restartTimer) {
        clearTimeout(entry.restartTimer);
        entry.restartTimer = null;
      }
      this.entries.delete(entry.spec.uprojectPath);
      this.emit('editor_error', { uprojectPath: entry.spec.uprojectPath, error });
    });

    proc.on('exit', (code, signal) => {
      if (entry.proc === proc) {
        entry.proc = null;
      }
      this.emit('editor_exited', {
        uprojectPath: entry.spec.uprojectPath,
        code,
        signal,
      });
      if (entry.stopping) return;

      const maxRestarts = entry.spec.maxRestarts ?? 5;
      if (entry.restarts >= maxRestarts) {
        this.emit('editor_restart_exhausted', {
          uprojectPath: entry.spec.uprojectPath,
          restarts: entry.restarts,
        });
        return;
      }
      const delayMs = entry.spec.restartDelayMs ?? 1_000;
      entry.restarts += 1;
      entry.restartTimer = setTimeout(() => {
        entry.restartTimer = null;
        this.launch(entry);
      }, delayMs);
    });
  }

  stopProject(uprojectPath: string): void {
    const entry = this.entries.get(uprojectPath);
    if (!entry) return;
    entry.stopping = true;
    if (entry.restartTimer) {
      clearTimeout(entry.restartTimer);
      entry.restartTimer = null;
    }
    if (entry.proc) {
      entry.proc.kill('SIGTERM');
      entry.proc = null;
    }
    this.entries.delete(uprojectPath);
  }

  isManaged(uprojectPath: string): boolean {
    return this.entries.has(uprojectPath);
  }

  stopAll(): void {
    for (const uprojectPath of Array.from(this.entries.keys())) {
      this.stopProject(uprojectPath);
    }
  }
}
