import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { validateCompanionFilePath } from '@shared/core/skills/validation';
import {
  SkillPickerError,
  _clearPickedZipPathsForTests,
  readDroppedSkillPath,
  readPickedSkillZipSafe,
  readSkillFolderSafe,
  readSkillZipSafe,
} from './skill-fs-picker';

const tempDirs: string[] = [];

async function makeTempDir(): Promise<string> {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'switch-skill-picker-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  _clearPickedZipPathsForTests();
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) {
      await fs.rm(dir, { recursive: true, force: true });
    }
  }
});

describe('readSkillFolderSafe', () => {
  it('skips symlinks, dot-folders, disallowed types, and binaries locally', async () => {
    const root = await makeTempDir();
    const outside = await makeTempDir();
    const secretFile = path.join(outside, 'secret.md');
    await fs.writeFile(secretFile, 'TOP_SECRET');

    await fs.writeFile(path.join(root, 'SKILL.md'), '---\nname: demo\n---\n# Demo\n');
    await fs.mkdir(path.join(root, 'references'));
    await fs.writeFile(path.join(root, 'references', 'guide.md'), '# Guide\n');
    await fs.mkdir(path.join(root, '.git'));
    await fs.writeFile(path.join(root, '.git', 'config'), '[core]\n');
    await fs.writeFile(path.join(root, '.env'), 'API_KEY=123\n');
    await fs.mkdir(path.join(root, 'scripts'));
    await fs.writeFile(path.join(root, 'scripts', 'helper.py'), 'print(1)\n');
    await fs.writeFile(path.join(root, 'binary.txt'), Buffer.from([0x61, 0x00, 0x62]));
    await fs.symlink(secretFile, path.join(root, 'leak.md'));

    const picked = await readSkillFolderSafe(root);
    expect(Object.keys(picked.files).sort()).toEqual(['SKILL.md', 'references/guide.md']);
    expect(picked.files['leak.md']).toBeUndefined();

    const skippedMap = Object.fromEntries(picked.skippedFiles.map((s) => [s.path, s.reason]));
    expect(skippedMap['.git']).toBe('hidden folder');
    expect(skippedMap['.env']).toBe('hidden file');
    expect(skippedMap['leak.md']).toBe('link');
    expect(skippedMap['scripts/helper.py']).toBe('not a text file type skills allow');
    expect(skippedMap['binary.txt']).toBe('not plain text');
  });

  it('refuses folders exceeding the 512 KB upload cap', async () => {
    const root = await makeTempDir();
    await fs.writeFile(path.join(root, 'SKILL.md'), '---\nname: big\n---\n# Big\n');
    await fs.writeFile(path.join(root, 'huge.md'), 'a'.repeat(520 * 1024));

    await expect(readSkillFolderSafe(root)).rejects.toThrow(/512 KB/);
  });

  it('refuses folders without SKILL.md using the design copy as a SkillPickerError', async () => {
    const root = await makeTempDir();
    await fs.writeFile(path.join(root, 'notes.md'), '# Just notes\n');

    await expect(readSkillFolderSafe(root)).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof SkillPickerError && err.message === "There's no SKILL.md in that folder."
    );
  });

  it('skips unreadable files with a reason instead of aborting', async () => {
    const root = await makeTempDir();
    await fs.writeFile(path.join(root, 'SKILL.md'), '---\nname: ok\n---\n# OK\n');
    const unreadable = path.join(root, 'locked.md');
    await fs.writeFile(unreadable, 'secret');
    await fs.chmod(unreadable, 0o000);
    try {
      const picked = await readSkillFolderSafe(root);
      expect(Object.keys(picked.files)).toEqual(['SKILL.md']);
      // Root user on Linux ignores 0o000; only assert skipped when non-root.
      if (process.getuid?.() !== 0) {
        expect(picked.skippedFiles).toContainEqual({
          path: 'locked.md',
          reason: 'could not be read',
        });
      }
    } finally {
      await fs.chmod(unreadable, 0o644);
    }
  });

  it('refuses symlinked zip files', async () => {
    const home = await makeTempDir();
    const realZip = path.join(home, 'real.zip');
    const linkZip = path.join(home, 'link.zip');
    await fs.writeFile(realZip, 'PK\x05\x06');
    await fs.symlink(realZip, linkZip);

    await expect(readSkillZipSafe(linkZip, { homeDir: home })).rejects.toThrow(/Symbolic links/);
    await expect(readPickedSkillZipSafe(linkZip)).rejects.toThrow(/Symbolic links/);
  });
});

describe('readDroppedSkillPath and readSkillZipSafe confinement', () => {
  async function setupFixture() {
    const home = await makeTempDir();
    const outside = await makeTempDir();

    // Normal folder and zip inside home
    const normalFolder = path.join(home, 'skills', 'demo');
    await fs.mkdir(normalFolder, { recursive: true });
    await fs.writeFile(path.join(normalFolder, 'SKILL.md'), '---\nname: demo\n---\n# Demo\n');

    const normalZip = path.join(home, 'skills', 'demo.zip');
    await fs.writeFile(normalZip, 'PK\x05\x06');

    const nonZip = path.join(home, 'skills', 'notes.txt');
    await fs.writeFile(nonZip, 'hello');

    // Dot-folder root (~/.hidden-skill and ~/.hidden.zip)
    const dotRootFolder = path.join(home, '.hidden-skill');
    await fs.mkdir(dotRootFolder);
    await fs.writeFile(path.join(dotRootFolder, 'SKILL.md'), '# Hidden\n');
    const dotRootZip = path.join(home, '.hidden.zip');
    await fs.writeFile(dotRootZip, 'PK\x05\x06');

    // Dot-folder in the middle (~/work/.secret/skill and ~/work/.secret/skill.zip)
    const dotMidFolder = path.join(home, 'work', '.secret', 'skill');
    await fs.mkdir(dotMidFolder, { recursive: true });
    await fs.writeFile(path.join(dotMidFolder, 'SKILL.md'), '# Mid\n');
    const dotMidZip = path.join(home, 'work', '.secret', 'skill.zip');
    await fs.writeFile(dotMidZip, 'PK\x05\x06');

    // Outside home
    const outsideFolder = path.join(outside, 'ext-skill');
    await fs.mkdir(outsideFolder);
    await fs.writeFile(path.join(outsideFolder, 'SKILL.md'), '# Outside\n');
    const outsideZip = path.join(outside, 'ext.zip');
    await fs.writeFile(outsideZip, 'PK\x05\x06');

    // Symlink in a parent directory pointing outside home and into a dot-folder
    const linkToOutside = path.join(home, 'safe-outside-link');
    await fs.symlink(outside, linkToOutside);
    const linkToDot = path.join(home, 'safe-dot-link');
    await fs.symlink(path.join(home, 'work', '.secret'), linkToDot);

    return {
      home,
      normalFolder,
      normalZip,
      nonZip,
      dotRootFolder,
      dotRootZip,
      dotMidFolder,
      dotMidZip,
      outsideFolder,
      outsideZip,
      parentLinkOutsideFolder: path.join(linkToOutside, 'ext-skill'),
      parentLinkOutsideZip: path.join(linkToOutside, 'ext.zip'),
      parentLinkDotFolder: path.join(linkToDot, 'skill'),
      parentLinkDotZip: path.join(linkToDot, 'skill.zip'),
    };
  }

  it('allows normal folder and zip paths inside home', async () => {
    const fx = await setupFixture();

    const droppedFolder = await readDroppedSkillPath(fx.normalFolder, { homeDir: fx.home });
    expect(droppedFolder.kind).toBe('folder');
    if (droppedFolder.kind === 'folder') {
      expect(Object.keys(droppedFolder.picked.files)).toEqual(['SKILL.md']);
    }

    const droppedZip = await readDroppedSkillPath(fx.normalZip, { homeDir: fx.home });
    expect(droppedZip.kind).toBe('zip');

    const zipChecked = await readSkillZipSafe(fx.normalZip, { homeDir: fx.home });
    expect(zipChecked.fileName).toBe('demo.zip');
  });

  it('refuses dot-folder roots for both drop-path and zipPath', async () => {
    const fx = await setupFixture();
    await expect(readDroppedSkillPath(fx.dotRootFolder, { homeDir: fx.home })).rejects.toThrow(
      /Hidden files and folders/
    );
    await expect(readSkillZipSafe(fx.dotRootZip, { homeDir: fx.home })).rejects.toThrow(
      /Hidden files and folders/
    );
  });

  it('refuses dot-folders in the middle of the path for both drop-path and zipPath', async () => {
    const fx = await setupFixture();
    await expect(readDroppedSkillPath(fx.dotMidFolder, { homeDir: fx.home })).rejects.toThrow(
      /Hidden files and folders/
    );
    await expect(readSkillZipSafe(fx.dotMidZip, { homeDir: fx.home })).rejects.toThrow(
      /Hidden files and folders/
    );
  });

  it('resolves parent directory symlinks before checking home and hidden-segment rules', async () => {
    const fx = await setupFixture();
    await expect(
      readDroppedSkillPath(fx.parentLinkOutsideFolder, { homeDir: fx.home })
    ).rejects.toThrow(/inside your home directory/);
    await expect(readSkillZipSafe(fx.parentLinkOutsideZip, { homeDir: fx.home })).rejects.toThrow(
      /inside your home directory/
    );

    await expect(
      readDroppedSkillPath(fx.parentLinkDotFolder, { homeDir: fx.home })
    ).rejects.toThrow(/Hidden files and folders/);
    await expect(readSkillZipSafe(fx.parentLinkDotZip, { homeDir: fx.home })).rejects.toThrow(
      /Hidden files and folders/
    );
  });

  it('refuses paths outside home for both drop-path and unpicked zipPath, telling the user to use the picker', async () => {
    const fx = await setupFixture();
    await expect(readDroppedSkillPath(fx.outsideFolder, { homeDir: fx.home })).rejects.toThrow(
      /Choose a folder or Choose a zip/
    );
    await expect(readSkillZipSafe(fx.outsideZip, { homeDir: fx.home })).rejects.toThrow(
      /inside your home directory/
    );
  });

  it('accepts a zip outside home once chosen through pickSkillZip, while refusing the same path unpicked', async () => {
    const fx = await setupFixture();
    await expect(readSkillZipSafe(fx.outsideZip, { homeDir: fx.home })).rejects.toThrow(
      /inside your home directory/
    );

    const picked = await readPickedSkillZipSafe(fx.outsideZip);
    expect(picked.fileName).toBe('ext.zip');

    const accepted = await readSkillZipSafe(picked.zipPath, { homeDir: fx.home });
    expect(accepted.fileName).toBe('ext.zip');
  });

  it('refuses non-.zip paths passed as zipPath', async () => {
    const fx = await setupFixture();
    await expect(readSkillZipSafe(fx.nonZip, { homeDir: fx.home })).rejects.toThrow(/\.zip file/);
    await expect(readDroppedSkillPath(fx.nonZip, { homeDir: fx.home })).rejects.toThrow(
      /Drop a folder or a \.zip/
    );
  });

  it('refuses a dropped folder that has no SKILL.md at its root', async () => {
    const fx = await setupFixture();
    const emptyFolder = path.join(fx.home, 'skills', 'no-skill-md');
    await fs.mkdir(emptyFolder, { recursive: true });
    await fs.writeFile(path.join(emptyFolder, 'notes.md'), '# Not a skill\n');

    await expect(readDroppedSkillPath(emptyFolder, { homeDir: fx.home })).rejects.toThrow(
      /SKILL\.md/
    );
  });
});

describe('validateCompanionFilePath path length limits', () => {
  it('enforces the 200-character total path limit and 255-byte UTF-8 segment limit', () => {
    expect(validateCompanionFilePath(`${'a'.repeat(197)}.md`, [])).toBeNull();
    expect(validateCompanionFilePath(`${'a'.repeat(198)}.md`, [])).toMatch(
      /at most 200 characters/
    );
    expect(validateCompanionFilePath(`${'😀'.repeat(64)}.md`, [])).toMatch(/at most 255 bytes/);
  });
});
