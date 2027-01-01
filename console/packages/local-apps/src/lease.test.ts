import { describe, expect, it, vi } from 'vitest';
import { InstanceLeaseManager, type LeaseQueueUpdate } from './lease';

describe('InstanceLeaseManager', () => {
  it('enforces mutual exclusion, emits queue position updates, and promotes FIFO waiters', async () => {
    const mgr = new InstanceLeaseManager();
    const updates: LeaseQueueUpdate[] = [];

    const first = await mgr.acquire('blender-1', {
      turnId: 'turn-1',
      holderLabel: 'Thread A',
      ttlMs: 5_000,
    });
    expect(mgr.getHolder('blender-1')).toEqual({ turnId: 'turn-1', holderLabel: 'Thread A' });

    const secondPromise = mgr.acquire('blender-1', {
      turnId: 'turn-2',
      holderLabel: 'Thread B',
      ttlMs: 5_000,
      onQueueUpdate: (u) => updates.push(u),
    });
    const thirdPromise = mgr.acquire('blender-1', {
      turnId: 'turn-3',
      holderLabel: 'Thread C',
      ttlMs: 5_000,
      onQueueUpdate: (u) => updates.push(u),
    });

    expect(mgr.queueLength('blender-1')).toBe(2);
    expect(updates).toEqual([
      { instanceId: 'blender-1', position: 1, holderLabel: 'Thread A' },
      { instanceId: 'blender-1', position: 2, holderLabel: 'Thread A' },
    ]);

    first.release();
    const second = await secondPromise;
    expect(second.turnId).toBe('turn-2');
    expect(mgr.getHolder('blender-1')?.turnId).toBe('turn-2');
    expect(updates[2]).toEqual({
      instanceId: 'blender-1',
      position: 1,
      holderLabel: 'Thread B',
    });

    second.release();
    const third = await thirdPromise;
    expect(third.turnId).toBe('turn-3');
    third.release();
    expect(mgr.getHolder('blender-1')).toBeNull();
    mgr.dispose();
  });

  it('releases lease automatically on TTL expiry and on instance disconnect', async () => {
    vi.useFakeTimers();
    try {
      const mgr = new InstanceLeaseManager();
      await mgr.acquire('ue-1', { turnId: 'turn-a', holderLabel: 'A', ttlMs: 100 });
      const waiter = mgr.acquire('ue-1', { turnId: 'turn-b', holderLabel: 'B', ttlMs: 500 });

      vi.advanceTimersByTime(100);
      const granted = await waiter;
      expect(granted.turnId).toBe('turn-b');

      // Simulate worker crash/disconnect
      mgr.releaseAllForInstance('ue-1');
      expect(mgr.getHolder('ue-1')).toBeNull();
      mgr.dispose();
    } finally {
      vi.useRealTimers();
    }
  });
});
