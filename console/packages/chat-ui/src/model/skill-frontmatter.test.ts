import { describe, expect, it } from 'vitest';
import { hasSkillHeader, isFallbackSkillName, setFrontmatterKeyInPlace } from './skill-frontmatter';

describe('setFrontmatterKeyInPlace', () => {
  it('adds a header above a body that starts with blank lines, without keeping them', () => {
    expect(setFrontmatterKeyInPlace('\n\n# Notes\n', 'name', 'notes')).toBe(
      '---\nname: notes\n---\n\n# Notes\n'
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
