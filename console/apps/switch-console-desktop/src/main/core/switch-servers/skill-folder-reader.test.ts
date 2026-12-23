import { chmod, mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { DEFAULT_SKILL_LIMITS } from '@switch-console/chat-ui/model/skill-files';
import { afterEach, describe, expect, it } from 'vitest';
import { readSkillFolderSafe } from './skill-folder-reader';
import { clearPickedSkillFolderPaths, recordPickedSkillFolderPath } from './skill-fs-picker';

const tempDirs: string[] = [];

async function makeHomeWithSkill(folderName = 'my-skill'): Promise<{ home: string; root: string }> {
  const home = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-home-'));
  tempDirs.push(home);
  const root = path.join(home, folderName);
  await mkdir(root, { recursive: true });
  return { home, root };
}

afterEach(async () => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) {
      await chmod(dir, 0o700).catch(() => undefined);
      await rm(dir, { recursive: true, force: true });
    }
  }
});

describe('readSkillFolderSafe', () => {
  it('allows runnable scripts and skips symlinks, dot-folders, hidden files, and disallowed types', async () => {
    const { home, root } = await makeHomeWithSkill();

    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await mkdir(path.join(root, 'references'));
    await writeFile(path.join(root, 'references', 'guide.md'), '# Guide\n');
    await writeFile(path.join(root, 'LICENSE'), 'MIT\n');
    await writeFile(path.join(root, 'script.py'), 'print(1)\n');
    await writeFile(path.join(root, 'run.sh'), '#!/bin/sh\necho hi\n');
    await writeFile(path.join(root, 'page.html'), '<html></html>\n');
    await writeFile(path.join(root, '.env'), 'SECRET=1\n');
    await mkdir(path.join(root, '.git'));
    await writeFile(path.join(root, '.git', 'config'), '[core]\n');
    await symlink('/etc/hosts', path.join(root, 'escape.md'));

    const result = await readSkillFolderSafe(root, { homeDir: home });
    const paths = result.entries.map((e) => e.relativePath).sort();
    expect(paths).toEqual(['LICENSE', 'SKILL.md', 'references/guide.md', 'run.sh', 'script.py']);
    expect(result.skippedFiles).toEqual([
      { path: '.env', reason: 'hidden file' },
      { path: '.git/', reason: 'hidden folder' },
      { path: 'escape.md', reason: 'symlink' },
      { path: 'page.html', reason: 'not a text or script file type skills allow' },
    ]);
  });

  it('rejects folders with allowed files but no root SKILL.md locally before upload', async () => {
    const { home, root } = await makeHomeWithSkill('no-skill-md');
    await writeFile(path.join(root, 'notes.md'), '# Just notes\n');
    await expect(readSkillFolderSafe(root, { homeDir: home })).rejects.toThrow(
      "There's no SKILL.md in that folder."
    );
  });

  it('skips an unreadable file or subfolder instead of aborting the whole folder read', async () => {
    if (process.platform === 'win32' || process.getuid?.() === 0) return;
    const { home, root } = await makeHomeWithSkill('partial-perm');
    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    const lockedFile = path.join(root, 'locked.md');
    await writeFile(lockedFile, 'secret');
    await chmod(lockedFile, 0o000);
    const lockedDir = path.join(root, 'locked-dir');
    await mkdir(lockedDir);
    await writeFile(path.join(lockedDir, 'a.md'), 'hi');
    await chmod(lockedDir, 0o000);

    try {
      const result = await readSkillFolderSafe(root, { homeDir: home });
      expect(result.entries.map((e) => e.relativePath)).toEqual(['SKILL.md']);
      expect(result.skippedFiles).toEqual([
        { path: 'locked-dir/', reason: 'unreadable folder' },
        { path: 'locked.md', reason: 'unreadable file' },
      ]);
    } finally {
      await chmod(lockedFile, 0o600).catch(() => undefined);
      await chmod(lockedDir, 0o700).catch(() => undefined);
    }
  });

  it('caps how many entries the folder walk reads', async () => {
    const { home, root } = await makeHomeWithSkill('cap');
    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await writeFile(path.join(root, 'a.md'), 'a');
    await writeFile(path.join(root, 'b.md'), 'b');
    await expect(readSkillFolderSafe(root, { maxWalkEntries: 2, homeDir: home })).rejects.toThrow(
      /too many files to scan/
    );
  });

  it('enforces configurable uploadMaxBytes limit', async () => {
    const { home, root } = await makeHomeWithSkill('big');
    await writeFile(path.join(root, 'SKILL.md'), '# Skill\n');
    await writeFile(path.join(root, 'huge.md'), 'x'.repeat(2048));

    await expect(
      readSkillFolderSafe(root, {
        homeDir: home,
        limits: { ...DEFAULT_SKILL_LIMITS, uploadMaxBytes: 1024 },
      })
    ).rejects.toThrow(/1 KB/);
  });

  it('does not count a wrapper folder SKILL.md toward the 20 companion file limit', async () => {
    const { home, root } = await makeHomeWithSkill('wrapped-20');
    const inner = path.join(root, 'my-skill');
    await mkdir(inner, { recursive: true });
    for (let i = 0; i < 20; i += 1) {
      await writeFile(path.join(inner, `a-${String(i).padStart(2, '0')}.md`), `file ${i}\n`);
    }
    // Alphabetically after all 20 companions!
    await writeFile(path.join(inner, 'SKILL.md'), '---\nname: wrapped-20\n---\n# Hi\n');

    const res = await readSkillFolderSafe(root, { homeDir: home });
    expect(res.entries.some((e) => e.relativePath === 'my-skill/SKILL.md')).toBe(true);
    expect(res.entries).toHaveLength(21);
  });

  it('allows an OS-picked dot-folder (e.g. ~/.claude/skills/x) while still skipping dot-folders inside it', async () => {
    const { home } = await makeHomeWithSkill('dot-picked');
    const picked = path.join(home, '.claude', 'skills', 'my-skill');
    await mkdir(path.join(picked, '.git'), { recursive: true });
    await writeFile(path.join(picked, 'SKILL.md'), '# Claude skill\n');
    await writeFile(path.join(picked, '.git', 'HEAD'), 'ref: refs/heads/main\n');

    clearPickedSkillFolderPaths();
    await expect(readSkillFolderSafe(picked, { homeDir: home })).rejects.toThrow(/Hidden/);

    recordPickedSkillFolderPath(picked);
    try {
      const res = await readSkillFolderSafe(picked, { homeDir: home });
      expect(res.entries.map((e) => e.relativePath)).toEqual(['SKILL.md']);
      expect(res.skippedFiles).toContainEqual({ path: '.git/', reason: 'hidden folder' });
    } finally {
      clearPickedSkillFolderPaths();
    }
  });

  it('refuses oversized files in readRegularFileNoFollow before reading', async () => {
    const { readRegularFileNoFollow, SkillFileTooLargeError } =
      await import('./skill-folder-reader');
    const dir = await mkdtemp(path.join(os.tmpdir(), 'skill-big-zip-'));
    try {
      const zipPath = path.join(dir, 'big.zip');
      await writeFile(zipPath, Buffer.alloc(4096, 0x41));
      await expect(
        readRegularFileNoFollow(zipPath, {
          maxBytes: 1024,
          tooLargeMessage: 'Zip is too big.',
        })
      ).rejects.toBeInstanceOf(SkillFileTooLargeError);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it('bounds folder file reads with remaining uploadMaxBytes and rethrows size errors', async () => {
    const dir = await mkdtemp(path.join(os.tmpdir(), 'skill-folder-cap-'));
    try {
      await writeFile(path.join(dir, 'SKILL.md'), '---\nname: cap\n---\n# Hi\n');
      await writeFile(path.join(dir, 'notes.md'), 'x'.repeat(2048));
      recordPickedSkillFolderPath(dir);
      await expect(
        readSkillFolderSafe(dir, {
          limits: { ...DEFAULT_SKILL_LIMITS, uploadMaxBytes: 1024 },
        })
      ).rejects.toThrow(/too big to upload/i);
    } finally {
      clearPickedSkillFolderPaths();
      await rm(dir, { recursive: true, force: true });
    }
  });
});
