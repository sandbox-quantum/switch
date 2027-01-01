export interface LeaseQueueUpdate {
  instanceId: string;
  position: number;
  holderLabel: string;
}

export interface AcquireLeaseOptions {
  turnId: string;
  holderLabel: string;
  ttlMs?: number;
  onQueueUpdate?: (update: LeaseQueueUpdate) => void;
}

export interface TurnLeaseHandle {
  readonly instanceId: string;
  readonly turnId: string;
  readonly holderLabel: string;
  renew(ttlMs?: number): boolean;
  release(): void;
}

interface ActiveLease {
  instanceId: string;
  turnId: string;
  holderLabel: string;
  ttlMs: number;
  timer: ReturnType<typeof setTimeout>;
}

interface QueuedWaiter {
  options: AcquireLeaseOptions;
  resolve: (handle: TurnLeaseHandle) => void;
}

const DEFAULT_LEASE_TTL_MS = 120_000;

/**
 * Exclusive per-instance turn lease and FIFO waiter queue.
 * Prevents concurrent remote Slack/Discord threads or agents from clobbering
 * camera framing, active selection, and undo history on the same Blender or
 * Unreal instance.
 */
export class InstanceLeaseManager {
  private readonly active = new Map<string, ActiveLease>();
  private readonly queues = new Map<string, QueuedWaiter[]>();

  getHolder(instanceId: string): { turnId: string; holderLabel: string } | null {
    const lease = this.active.get(instanceId);
    if (!lease) return null;
    return { turnId: lease.turnId, holderLabel: lease.holderLabel };
  }

  queueLength(instanceId: string): number {
    return this.queues.get(instanceId)?.length ?? 0;
  }

  async acquire(instanceId: string, options: AcquireLeaseOptions): Promise<TurnLeaseHandle> {
    const current = this.active.get(instanceId);
    if (!current) {
      return this.grant(instanceId, options);
    }
    if (current.turnId === options.turnId) {
      this.renewInternal(instanceId, options.turnId, options.ttlMs);
      return this.makeHandle(instanceId, options.turnId, current.holderLabel);
    }

    return new Promise<TurnLeaseHandle>((resolve) => {
      const queue = this.queues.get(instanceId) ?? [];
      queue.push({ options, resolve });
      this.queues.set(instanceId, queue);
      options.onQueueUpdate?.({
        instanceId,
        position: queue.length,
        holderLabel: current.holderLabel,
      });
    });
  }

  release(instanceId: string, turnId: string): void {
    const current = this.active.get(instanceId);
    if (!current || current.turnId !== turnId) return;
    clearTimeout(current.timer);
    this.active.delete(instanceId);
    this.promoteNext(instanceId);
  }

  /**
   * Release any active lease on `instanceId` (e.g. when a Blender/Unreal worker
   * crashes or disconnects) and advance the queue.
   */
  releaseAllForInstance(instanceId: string): void {
    const current = this.active.get(instanceId);
    if (current) {
      clearTimeout(current.timer);
      this.active.delete(instanceId);
    }
    this.promoteNext(instanceId);
  }

  dispose(): void {
    for (const lease of this.active.values()) {
      clearTimeout(lease.timer);
    }
    this.active.clear();
    this.queues.clear();
  }

  private grant(instanceId: string, options: AcquireLeaseOptions): TurnLeaseHandle {
    const ttlMs = options.ttlMs ?? DEFAULT_LEASE_TTL_MS;
    const timer = setTimeout(() => {
      this.release(instanceId, options.turnId);
    }, ttlMs);
    this.active.set(instanceId, {
      instanceId,
      turnId: options.turnId,
      holderLabel: options.holderLabel,
      ttlMs,
      timer,
    });
    return this.makeHandle(instanceId, options.turnId, options.holderLabel);
  }

  private renewInternal(instanceId: string, turnId: string, ttlMs?: number): boolean {
    const current = this.active.get(instanceId);
    if (!current || current.turnId !== turnId) return false;
    clearTimeout(current.timer);
    const nextTtl = ttlMs ?? current.ttlMs;
    current.ttlMs = nextTtl;
    current.timer = setTimeout(() => {
      this.release(instanceId, turnId);
    }, nextTtl);
    return true;
  }

  private promoteNext(instanceId: string): void {
    const queue = this.queues.get(instanceId);
    if (!queue || queue.length === 0) {
      this.queues.delete(instanceId);
      return;
    }
    const next = queue.shift()!;
    const handle = this.grant(instanceId, next.options);
    if (queue.length === 0) {
      this.queues.delete(instanceId);
    } else {
      for (let i = 0; i < queue.length; i++) {
        queue[i]!.options.onQueueUpdate?.({
          instanceId,
          position: i + 1,
          holderLabel: handle.holderLabel,
        });
      }
    }
    next.resolve(handle);
  }

  private makeHandle(instanceId: string, turnId: string, holderLabel: string): TurnLeaseHandle {
    return {
      instanceId,
      turnId,
      holderLabel,
      renew: (ttlMs?: number) => this.renewInternal(instanceId, turnId, ttlMs),
      release: () => this.release(instanceId, turnId),
    };
  }
}
