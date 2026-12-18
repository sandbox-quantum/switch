import { mkdir, mkdtemp, realpath, rm, symlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  clearPickedSkillFilePaths,
  confineUserSkillPath,
  isPickedSkillFilePath,
  recordPickedSkillFilePath,
} from './skill-fs-picker';

const tempDirs: string[] = [];

async function makeTemp(prefix: string): Promise<string> {
  const dir = await mkdtemp(path.join(os.tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  clearPickedSkillFilePaths();
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) await rm(dir, { recursive: true, force: true });
  }
});

describe('confineUserSkillPath & picked-zip set', () => {
  it('accepts a regular folder inside homeDir', async () => {
    const home = await makeTemp('skill-home-');
    const folder = path.join(home, 'skills', 'release');
    await mkdir(folder, { recursive: true });
    expect(await confineUserSkillPath(folder, { kind: 'folder', homeDir: home })).toBe(
      await realpath(folder)
    );
  });

  it('accepts a regular .zip file inside homeDir', async () => {
    const home = await makeTemp('skill-home-');
    const zip = path.join(home, 'Downloads', 'my-skill.zip');
    await mkdir(path.dirname(zip), { recursive: true });
    await writeFile(zip, 'PK');
    expect(await confineUserSkillPath(zip, { kind: 'zip', homeDir: home })).toBe(
      await realpath(zip)
    );
  });

  it('rejects empty path and NUL bytes', async () => {
    const home = await makeTemp('skill-home-');
    await expect(confineUserSkillPath('', { kind: 'folder', homeDir: home })).rejects.toThrow(
      /Invalid/
    );
    await expect(
      confineUserSkillPath(`${home}/a\0b`, { kind: 'folder', homeDir: home })
    ).rejects.toThrow(/Invalid/);
  });

  it('rejects a path outside homeDir', async () => {
    const home = await makeTemp('skill-home-');
    const outside = await makeTemp('skill-outside-');
    await expect(confineUserSkillPath(outside, { kind: 'folder', homeDir: home })).rejects.toThrow(
      /inside your home folder/
    );
  });

  it('rejects homeDir itself', async () => {
    const home = await makeTemp('skill-home-');
    await expect(confineUserSkillPath(home, { kind: 'folder', homeDir: home })).rejects.toThrow(
      /inside your home folder/
    );
  });

  it('rejects hidden folder segments like .ssh', async () => {
    const home = await makeTemp('skill-home-');
    const ssh = path.join(home, '.ssh');
    await mkdir(ssh);
    await expect(confineUserSkillPath(ssh, { kind: 'folder', homeDir: home })).rejects.toThrow(
      /Hidden folders/
    );
  });

  it('rejects nested hidden segments like work/.secret/skill', async () => {
    const home = await makeTemp('skill-home-');
    const nested = path.join(home, 'work', '.secret', 'skill');
    await mkdir(nested, { recursive: true });
    await expect(confineUserSkillPath(nested, { kind: 'folder', homeDir: home })).rejects.toThrow(
      /Hidden folders/
    );
  });

  it('rejects a symlink target', async () => {
    const home = await makeTemp('skill-home-');
    const target = path.join(home, 'real-skill');
    const link = path.join(home, 'link-skill');
    await mkdir(target);
    await symlink(target, link);
    await expect(confineUserSkillPath(link, { kind: 'folder', homeDir: home })).rejects.toThrow(
      /Symbolic links/
    );
  });

  it('rejects a folder reached through a symlinked parent', async () => {
    const home = await makeTemp('skill-home-');
    const realParent = path.join(home, 'real-parent');
    const child = path.join(realParent, 'skill');
    const linkParent = path.join(home, 'link-parent');
    await mkdir(child, { recursive: true });
    await symlink(realParent, linkParent);
    await expect(
      confineUserSkillPath(path.join(linkParent, 'skill'), { kind: 'folder', homeDir: home })
    ).rejects.toThrow(/symbolic link/i);
  });

  it('rejects non-.zip files for kind=zip', async () => {
    const home = await makeTemp('skill-home-');
    const txt = path.join(home, 'notes.txt');
    await writeFile(txt, 'hi');
    await expect(confineUserSkillPath(txt, { kind: 'zip', homeDir: home })).rejects.toThrow(
      /\.zip archive/
    );
  });

  it('rejects a directory for kind=zip and a file for kind=folder', async () => {
    const home = await makeTemp('skill-home-');
    const dir = path.join(home, 'fake.zip');
    const file = path.join(home, 'not-a-dir');
    await mkdir(dir);
    await writeFile(file, 'hi');
    await expect(confineUserSkillPath(dir, { kind: 'zip', homeDir: home })).rejects.toThrow(
      /not a regular \.zip/
    );
    await expect(confineUserSkillPath(file, { kind: 'folder', homeDir: home })).rejects.toThrow(
      /not a regular folder/
    );
  });

  it('rejects a symlink named .zip', async () => {
    const home = await makeTemp('skill-home-');
    const secret = path.join(home, 'secret.txt');
    const link = path.join(home, 'trick.zip');
    await writeFile(secret, 'secret');
    await symlink(secret, link);
    await expect(confineUserSkillPath(link, { kind: 'zip', homeDir: home })).rejects.toThrow(
      /Symbolic links/
    );
  });

  it('allows an explicitly picked zip outside homeDir when allowPickedFile is set', async () => {
    const home = await makeTemp('skill-home-');
    const outside = await makeTemp('skill-external-');
    const zip = path.join(outside, 'picked.zip');
    await writeFile(zip, 'PK');

    expect(isPickedSkillFilePath(zip)).toBe(false);
    await expect(
      confineUserSkillPath(zip, { kind: 'zip', homeDir: home, allowPickedFile: true })
    ).rejects.toThrow(/inside your home folder/);

    recordPickedSkillFilePath(zip);
    expect(isPickedSkillFilePath(zip)).toBe(true);
    expect(
      await confineUserSkillPath(zip, { kind: 'zip', homeDir: home, allowPickedFile: true })
    ).toBe(await realpath(zip));
  });

  it('accepts a picked .md only as an md file', async () => {
    const home = await makeTemp('skill-home-');
    const outside = await makeTemp('skill-external-');
    const md = path.join(outside, 'Notes.MD');
    const zip = path.join(outside, 'bundle.zip');
    await writeFile(md, '# notes');
    await writeFile(zip, 'PK');
    recordPickedSkillFilePath(md);
    recordPickedSkillFilePath(zip);

    expect(
      await confineUserSkillPath(md, { kind: 'md', homeDir: home, allowPickedFile: true })
    ).toBe(await realpath(md));
    await expect(
      confineUserSkillPath(zip, { kind: 'md', homeDir: home, allowPickedFile: true })
    ).rejects.toThrow(/must be a \.md file/);
    await expect(
      confineUserSkillPath(md, { kind: 'zip', homeDir: home, allowPickedFile: true })
    ).rejects.toThrow(/must be a \.zip archive/);
  });

  it('refuses an unpicked .md outside home or under a dot folder', async () => {
    const home = await makeTemp('skill-home-');
    const outside = await makeTemp('skill-external-');
    const outsideMd = path.join(outside, 'skill.md');
    await writeFile(outsideMd, '# skill');
    await mkdir(path.join(home, '.ssh'), { recursive: true });
    const hiddenMd = path.join(home, '.ssh', 'skill.md');
    await writeFile(hiddenMd, '# skill');

    await expect(
      confineUserSkillPath(outsideMd, { kind: 'md', homeDir: home, allowPickedFile: true })
    ).rejects.toThrow(/inside your home folder/);
    await expect(
      confineUserSkillPath(hiddenMd, { kind: 'md', homeDir: home, allowPickedFile: true })
    ).rejects.toThrow(/Hidden folders/);
  });

  it('rejects missing paths cleanly', async () => {
    const home = await makeTemp('skill-home-');
    await expect(
      confineUserSkillPath(path.join(home, 'missing.zip'), { kind: 'zip', homeDir: home })
    ).rejects.toThrow(/could not be found/);
  });
});
