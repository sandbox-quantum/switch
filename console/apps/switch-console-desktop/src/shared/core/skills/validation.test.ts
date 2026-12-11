import { describe, expect, it } from 'vitest';
import {
  MAX_SKILL_FILE_PATH_CHARS,
  MAX_SKILL_FILE_SEGMENT_BYTES,
  isAllowedSkillFilePath,
  skillPathCollisionKey,
  validateCompanionFilePath,
} from './validation';

describe('skills validation (aligned with server rules)', () => {
  it('treats case-folding equivalents such as ß.md and SS.md as collisions', () => {
    expect(skillPathCollisionKey('ß.md')).toBe(skillPathCollisionKey('SS.md'));
    expect(validateCompanionFilePath('SS.md', ['ß.md'])).toMatch(/already a file called ß\.md/i);
    expect(validateCompanionFilePath('Notes.md', ['notes.md'])).toMatch(
      /already a file called notes\.md/i
    );
  });

  it('rejects file/folder prefix collisions', () => {
    expect(validateCompanionFilePath('guides', ['guides/intro.md'])).toMatch(/text files|folder/i);
    expect(validateCompanionFilePath('guides.md', ['guides.md/intro.md'])).toMatch(
      /already a folder/i
    );
    expect(validateCompanionFilePath('notes.md/sub.md', ['notes.md'])).toMatch(/already a file/i);
  });

  it('enforces whole-path 200-character and per-segment 255-byte limits', () => {
    const exact200 = `${'a'.repeat(197)}.md`;
    expect(exact200.length).toBe(200);
    expect(validateCompanionFilePath(exact200, [])).toBeNull();

    const over200 = `${'a'.repeat(MAX_SKILL_FILE_PATH_CHARS - 2)}.md`;
    expect(over200.length).toBe(201);
    expect(validateCompanionFilePath(over200, [])).toMatch(/at most 200 characters/i);

    // 85 * 3-byte UTF-8 chars = 255 bytes (+ '.md' = 258 bytes > 255 bytes, while char length is 88 <= 200)
    const multiByteSeg = `${'€'.repeat(85)}.md`;
    expect(new TextEncoder().encode(multiByteSeg).length).toBeGreaterThan(
      MAX_SKILL_FILE_SEGMENT_BYTES
    );
    expect(validateCompanionFilePath(multiByteSeg, [])).toMatch(/at most 255 bytes/i);
  });

  it('allows supported text and extensionless files and refuses scripts and binaries', () => {
    for (const ok of ['notes.md', 'data/schema.json', 'config.yaml', 'LICENSE', 'README']) {
      expect(isAllowedSkillFilePath(ok)).toBe(true);
      expect(validateCompanionFilePath(ok, [])).toBeNull();
    }

    for (const script of ['run.sh', 'helper.py', 'index.js', 'build.ts']) {
      expect(isAllowedSkillFilePath(script)).toBe(false);
      expect(validateCompanionFilePath(script, [])).toMatch(/Scripts can't be added yet/i);
    }

    for (const bad of ['photo.png', 'archive.zip', 'bin/tool.exe', 'Makefile']) {
      expect(isAllowedSkillFilePath(bad)).toBe(false);
      expect(validateCompanionFilePath(bad, [])).toMatch(/only hold text files/i);
    }
  });

  it('refuses hidden paths, traversal, SKILL.md, and OS-invalid segments', () => {
    expect(validateCompanionFilePath('.env', [])).toMatch(/start with a dot/i);
    expect(validateCompanionFilePath('.git/config.txt', [])).toMatch(/start with a dot/i);
    expect(validateCompanionFilePath('a/../b.md', [])).toMatch(/Invalid folder path/i);
    expect(validateCompanionFilePath('SKILL.md', [])).toMatch(/main file/i);
    expect(validateCompanionFilePath('CON.md', [])).toMatch(/reserved on Windows/i);
    expect(validateCompanionFilePath('bad:name.md', [])).toMatch(/can't contain/i);
  });
});
