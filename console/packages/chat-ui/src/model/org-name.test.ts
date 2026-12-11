import { describe, expect, it } from 'vitest';
import { normalizedOrgName, orgNameProblem } from './org-name';

const FAMILY = '\u{1F468}\u200D\u{1F469}\u200D\u{1F467}';
// "Café" with the accent as a separate mark: five characters, four once normalized.
const CAFE_DECOMPOSED = 'Cafe\u0301';
const INVISIBLE = "A name can't contain invisible characters.";
const LINE_BREAK = "A name can't contain a line break or a tab.";
const QUOTES = 'A name can\'t contain " or \\.';
const LONG = 'Use 64 characters or fewer.';
const NOTHING_READABLE = 'A name needs at least one letter, number or symbol.';

describe('normalizedOrgName', () => {
  it('composes accents and trims white space', () => {
    expect(normalizedOrgName(`\u00A0 ${CAFE_DECOMPOSED} \u2003`)).toBe('Café');
  });

  it('gives a name as long as the one checked', () => {
    const name = CAFE_DECOMPOSED.repeat(16);
    expect(orgNameProblem(name)).toBeNull();
    expect(Array.from(normalizedOrgName(name))).toHaveLength(64);
  });
});

describe('orgNameProblem', () => {
  it.each([
    ['Acme Labs'],
    ['  Acme Labs  '],
    ['Société Générale'],
    ['株式会社'],
    ['!'],
    ['A'.repeat(64)],
    [FAMILY.repeat(4)],
    ['Acme\u200Cname'],
    ['❤\uFE0F Acme'],
    ['\u0085Acme\u0085'],
  ])('takes %j', (name) => {
    expect(orgNameProblem(name)).toBeNull();
  });

  it('counts the characters of the normalized name', () => {
    expect(orgNameProblem(CAFE_DECOMPOSED.repeat(16))).toBeNull();
    expect(orgNameProblem(CAFE_DECOMPOSED.repeat(17))).toBe(LONG);
  });

  it.each([
    ['', 'Enter a name.'],
    ['   ', 'Enter a name.'],
    ['A'.repeat(65), LONG],
    ['\u{1F600}'.repeat(65), LONG],
    ['Two\nlines', LINE_BREAK],
    ['Tab\there', LINE_BREAK],
    ['Acme\u202Ename', INVISIBLE],
    ['Zero\u200Bwidth', INVISIBLE],
    ['Mixed\u200Edirection', INVISIBLE],
    ['Mixed\u200Fdirection', INVISIBLE],
    ['\uFEFFAcme', INVISIBLE],
    ['Hangul\u3164filler', INVISIBLE],
    ['Braille\u2800blank', INVISIBLE],
    ['Line\u2028separator', INVISIBLE],
    ['Paragraph\u2029separator', INVISIBLE],
    ['Grapheme\u034Fjoiner', INVISIBLE],
    ['Selector\uFE00one', INVISIBLE],
    ['The "Best" Org', QUOTES],
    ['Back\\slash', QUOTES],
    ['\u0301\u0301', NOTHING_READABLE],
    ['\u200D\u200D', NOTHING_READABLE],
  ])('refuses %j', (name, problem) => {
    expect(orgNameProblem(name)).toBe(problem);
  });
});
