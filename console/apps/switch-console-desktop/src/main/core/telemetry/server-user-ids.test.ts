import { beforeEach, describe, expect, it, vi } from 'vitest';

const { kept } = vi.hoisted(() => ({ kept: { value: null as Record<string, string> | null } }));

vi.mock('@main/db/kv', () => ({
  KV: class {
    get = vi.fn(async () => (kept.value === null ? null : { ...kept.value }));
    setOrThrow = vi.fn(async (_key: string, value: Record<string, string>) => {
      kept.value = { ...value };
    });
    delOrThrow = vi.fn(async () => {
      kept.value = null;
    });
  },
}));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn() } }));

const {
  forgetServerUserId,
  forgetServerUserIds,
  keepServerUserIdFrom,
  recordServerUserId,
  serverUserIdFor,
} = await import('./server-user-ids');

const ID = '0123456789abcdef0123456789abcdef';

beforeEach(() => {
  kept.value = null;
});

describe('the id each server reports the person under', () => {
  it('is kept per server and read back for that server only', async () => {
    await recordServerUserId('srv-a', ID);
    expect(await serverUserIdFor('srv-a')).toBe(ID);
    expect(await serverUserIdFor('srv-b')).toBeNull();
  });

  it('is read from a session response, and a response without one forgets it', async () => {
    await keepServerUserIdFrom('srv-a', { id: 'u', telemetry_user_id: ID });
    expect(await serverUserIdFor('srv-a')).toBe(ID);
    await keepServerUserIdFrom('srv-a', { id: 'u', telemetry_user_id: null });
    expect(await serverUserIdFor('srv-a')).toBeNull();
  });

  it('drops anything not shaped like a server pseudonym, so it cannot reach a payload', async () => {
    for (const odd of ['ada@example.com', 'abc', 'x'.repeat(65), 42, { id: ID }]) {
      await recordServerUserId('srv-a', odd);
      expect(await serverUserIdFor('srv-a')).toBeNull();
    }
  });

  it('is forgotten with the session, and every one of them when sharing is turned off', async () => {
    await recordServerUserId('srv-a', ID);
    await recordServerUserId('srv-b', ID);
    await forgetServerUserId('srv-a');
    expect(await serverUserIdFor('srv-a')).toBeNull();
    expect(await serverUserIdFor('srv-b')).toBe(ID);
    await forgetServerUserIds();
    expect(await serverUserIdFor('srv-b')).toBeNull();
  });

  it('applies changes in the order they were asked for', async () => {
    const writes = [recordServerUserId('srv-a', ID), forgetServerUserId('srv-a')];
    await Promise.all(writes);
    expect(await serverUserIdFor('srv-a')).toBeNull();
  });
});
