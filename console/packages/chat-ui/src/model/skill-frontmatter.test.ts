import { describe, expect, it } from 'vitest';
import { hasSkillHeader, setFrontmatterKeyInPlace } from './skill-frontmatter';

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
