import { describe, expect, it } from 'vitest';
import {
  hasSkillHeader,
  isFallbackSkillName,
  SKILL_NAME_NEEDS_ALNUM_MESSAGE,
  setFrontmatterKeyInPlace,
  skillHeaderProblem,
  slugifySkillTitle,
} from './skill-frontmatter';

describe('setFrontmatterKeyInPlace', () => {
  it('adds a header above a body that starts with blank lines, without keeping them', () => {
    expect(setFrontmatterKeyInPlace('\n\n# Notes\n', 'name', 'notes')).toBe(
      '---\nname: notes\n---\n\n# Notes\n'
    );
  });

  // The server's YAML reads these as numbers, so the server quotes them too.
  it.each(['0x_', '1_000', '0b1'])('quotes the name %s', (name) => {
    expect(setFrontmatterKeyInPlace('# Notes\n', 'name', name)).toBe(
      `---\nname: "${name}"\n---\n\n# Notes\n`
    );
  });
});

describe('hasSkillHeader', () => {
  it.each([
    ['a name and description', '---\nname: notes\ndescription: Takes notes\n---\n', true],
    [
      'a byte order mark before the header',
      '\uFEFF---\nname: notes\ndescription: Takes notes\n---\n',
      true,
    ],
    ['no header', '# Notes\n', false],
    ['a name but no description', '---\nname: notes\n---\n', false],
    ['an empty description', '---\nname: notes\ndescription: ""\n---\n', false],
  ])('%s', (_label, content, expected) => {
    expect(hasSkillHeader(content)).toBe(expected);
  });
});

describe('hasSkillHeader with a name YAML does not read as text', () => {
  // The server's YAML gives these no name, so it would fall back to a name
  // that isn't the skill's.
  it.each([
    '2048',
    '1.0',
    'true',
    'on',
    'null',
    '~',
    '2026-01-01',
    '[a, b]',
    '{a: b}',
    '# just a comment',
    '',
  ])('refuses name: %s', (name) => {
    expect(hasSkillHeader(`---\nname: ${name}\ndescription: Takes notes\n---\n`)).toBe(false);
  });

  it.each(['"2048"', "'true'", 'y', 'on-call', 'v1.0', 'notes # a comment', '|\n  notes'])(
    'accepts name: %s',
    (name) => {
      expect(hasSkillHeader(`---\nname: ${name}\ndescription: Takes notes\n---\n`)).toBe(true);
    }
  );

  it('accepts quoted keys and refuses a key given twice', () => {
    expect(hasSkillHeader('---\n"name": notes\n"description": Takes notes\n---\n')).toBe(true);
    expect(hasSkillHeader('---\nname: a\nname: b\ndescription: Takes notes\n---\n')).toBe(false);
  });
});

describe('isFallbackSkillName', () => {
  it('spots a preview that fell back to the default name', () => {
    const header = '---\nname: notes\ndescription: Takes notes\n---\n';
    expect(isFallbackSkillName('imported-skill', header)).toBe(true);
    expect(isFallbackSkillName('notes', header)).toBe(false);
    expect(
      isFallbackSkillName('imported-skill', '---\nname: Imported Skill\ndescription: d\n---\n')
    ).toBe(false);
  });
});

describe('hasSkillHeader with what it does not model', () => {
  it('accepts a quoted description wrapped over two lines, as safe_dump writes it', () => {
    const header =
      "---\nname: release-checklist\ndescription: 'Use when: the user asks for a release checklist, a deploy plan or anything\n  else that needs many words to say'\n---\n";
    expect(hasSkillHeader(header)).toBe(true);
  });

  it('leaves tags to the server, except the ones that clearly are not text', () => {
    expect(hasSkillHeader('---\nname: !!str 2048\ndescription: Takes notes\n---\n')).toBe(true);
    expect(hasSkillHeader('---\nname: !!int 2048\ndescription: Takes notes\n---\n')).toBe(false);
  });

  it('does not read key-like lines inside a wrapped quoted value as keys', () => {
    const header = '---\nmeta: "a\nname: 2048\nb"\nname: real\ndescription: Takes notes\n---\n';
    expect(hasSkillHeader(header)).toBe(true);
  });
});

describe('skillHeaderProblem', () => {
  it.each(['技能', '🚀', '"!!!"'])('asks for a letter or number in name: %s', (name) => {
    expect(skillHeaderProblem(`---\nname: ${name}\ndescription: Takes notes\n---\n`)).toBe(
      SKILL_NAME_NEEDS_ALNUM_MESSAGE
    );
  });
});

describe('reading a header from a dropped file', () => {
  // Long runs of blanks once made the header reader take seconds.
  it.each([
    [
      'a key line of spaces',
      '---\nname: foo\ndescription: bar\na' + ' '.repeat(65_000) + '\n---\n',
    ],
    ['a key line of tabs', '---\nname: foo\ndescription: bar\na' + '\t'.repeat(65_000) + '\n---\n'],
    ['a value with spaces', '---\nname: foo\ndescription: a' + ' '.repeat(65_000) + 'x\n---\n'],
  ])('reads %s of 64 KB quickly', (_label, content) => {
    const started = performance.now();
    hasSkillHeader(content);
    expect(performance.now() - started).toBeLessThan(200);
  });
});

describe('slugifySkillTitle', () => {
  it('trims leading and trailing dashes, and is quick on a long run of them', () => {
    expect(slugifySkillTitle('--Release notes!--')).toBe('release-notes');
    const started = performance.now();
    expect(slugifySkillTitle('a' + '-'.repeat(32_000) + 'b')).toBe('a' + '-'.repeat(63));
    expect(performance.now() - started).toBeLessThan(50);
  });
});
