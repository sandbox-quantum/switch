import { describe, expect, it } from 'vitest';
import { serviceGrantsSchema } from './service-grants';

const grant = {
  service: 'github',
  name: 'GitHub',
  access: 'write',
  resources: { installation_id: 7, repository_ids: [70, 72] },
  summary: 'helper can read and push to 2 repositories.',
};

describe('serviceGrantsSchema', () => {
  it("keeps what a GitHub grant's App reaches, and why each missing repository is missing", () => {
    const parsed = serviceGrantsSchema.parse({
      addressing_open: false,
      grants: [
        {
          ...grant,
          reach: {
            state: 'partial',
            checked_at: '2026-12-01T09:00:00Z',
            repositories: [
              { id: 70, name: 'example-org/project', state: 'ok', reason: null, fix_url: null },
              {
                id: 72,
                name: 'example-org/gone',
                state: 'missing',
                reason: 'not_in_installation',
                fix_url: null,
              },
            ],
          },
        },
      ],
    });
    expect(parsed.grants[0].reach?.state).toBe('partial');
    expect(parsed.grants[0].reach?.repositories[1]).toEqual({
      id: 72,
      name: 'example-org/gone',
      state: 'missing',
      reason: 'not_in_installation',
      fix_url: null,
    });
  });

  it('reads a grant from a server that does not say what it reaches', () => {
    const parsed = serviceGrantsSchema.parse({ addressing_open: false, grants: [grant] });
    expect(parsed.grants[0].reach).toBeUndefined();
  });
});
