import { describe, expect, it } from 'vitest';
import vectors from '../../../../../properties/contracts/controller-release-vectors.json';
import { releaseLine } from './release-line';

describe('releaseLine', () => {
  it('puts each version of the shared vectors on the line the server does', () => {
    const lines = vectors.lines as { version: string | null; line: string | null }[];
    expect(lines.length).toBeGreaterThan(10);
    for (const { version, line } of lines) expect(releaseLine(version)).toBe(line);
  });
});
