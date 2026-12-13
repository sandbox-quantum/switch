import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { providerRuntimeIds } from './registry';

const README = readFileSync(join(import.meta.dirname, '../../README.md'), 'utf8');

/** The first cell of every body row of the table under `heading`. */
function firstCells(heading: string): string[] {
  const section = README.split(`\n## ${heading}`)[1]?.split('\n## ')[0];
  if (section === undefined) throw new Error(`README.md has no "## ${heading}" section.`);
  return section
    .split('\n')
    .filter((line) => line.startsWith('| ') && !/^\|\s*(Provider|---)/.test(line))
    .map((line) => line.split('|')[1]!.trim());
}

describe('the README', () => {
  it('gives every provider a transport row', () => {
    const named = firstCells('Transports').map((cell) => cell.replace(/`/g, ''));
    expect(providerRuntimeIds().filter((id) => !named.includes(id))).toEqual([]);
  });

  it('gives every provider a row in the conformance and limits table', () => {
    const named = firstCells('Known provider limits').map((cell) => cell.split(' ')[0]);
    expect(providerRuntimeIds().filter((id) => !named.includes(id))).toEqual([]);
  });
});
