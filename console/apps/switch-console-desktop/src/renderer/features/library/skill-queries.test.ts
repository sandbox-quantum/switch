import { QueryClient } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@renderer/lib/ipc', () => ({ rpc: {} }));

const { invalidateSkills } = await import('./skill-queries');

describe('invalidateSkills', () => {
  it('refreshes every view a skill change shows in, rooms included', async () => {
    const client = new QueryClient();
    const keys = [
      ['library-skills', 'ws', 'all'],
      ['library-skill', 'ws', 'sk-1'],
      ['agent-room-skills', 'ws', 'a-1'],
      ['room-skills', 'ws', 'r-1'],
      ['skill-room-candidates', 'ws', 'sk-1', 'postmortem'],
      ['room-skill-library', 'ws'],
    ];
    for (const key of keys) client.setQueryData(key, []);
    await invalidateSkills(client, 'ws');
    for (const key of keys)
      expect(client.getQueryState(key)?.isInvalidated, key.join(' ')).toBe(true);
  });
});
