import { describe, expect, it } from 'vitest';
import { shownServerName, SWITCH_CLOUD_NAME } from './switch-cloud';

const CLOUD = 'https://cloud.example.com';

function row(patch: Partial<{ name: string; url: string; managed: boolean }>) {
  return { name: SWITCH_CLOUD_NAME, url: CLOUD, managed: false, ...patch };
}

describe('the name a server row is shown under', () => {
  it('is Switch Cloud for the row at the Cloud’s address, however it is spelt', () => {
    expect(shownServerName(row({ url: 'https://CLOUD.example.com/' }), CLOUD)).toBe('Switch Cloud');
  });

  it('carries its address once the Cloud is somewhere else', () => {
    expect(shownServerName(row({ url: 'https://old.example.com:8443' }), CLOUD)).toBe(
      'Switch Cloud (old.example.com:8443)'
    );
  });

  it('is the stored name when no Cloud is named, for any other name, and for a managed server', () => {
    expect(shownServerName(row({ url: 'https://old.example.com' }), null)).toBe('Switch Cloud');
    expect(shownServerName(row({ name: 'Team', url: 'https://old.example.com' }), CLOUD)).toBe(
      'Team'
    );
    expect(shownServerName(row({ managed: true, url: 'http://localhost:8000' }), CLOUD)).toBe(
      'Switch Cloud'
    );
  });
});
