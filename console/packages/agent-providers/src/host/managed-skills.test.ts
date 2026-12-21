import {
  lstat,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  realpath,
  rm,
  symlink,
  writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { prepareCodexSessionHome } from '../codex/home';
import { prepareOpencodeHome } from '../opencode/home';
import {
  buildFallbackSkillsContext,
  connectionSkill,
  isExecutableSkillFile,
  isSafeSkillFilePath,
  managedSkillSchema,
  noAskSkillsDir,
  parseSkillDescription,
  prepareClaudeSkillsPlugin,
  prepareSessionSkillsDir,
  removeSessionSkillsDir,
  sessionSkills,
  writeSkillBundle,
} from './managed-skills';

const tempDirs: string[] = [];

async function makeTemp(prefix: string): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  for (const dir of tempDirs.splice(0)) {
    await rm(dir, { recursive: true, force: true });
  }
});

describe('managed-skills', () => {
  it('validates safe relative paths for companion files', () => {
    expect(isSafeSkillFilePath('templates/checklist.md')).toBe(true);
    expect(isSafeSkillFilePath('notes.txt')).toBe(true);
    expect(isSafeSkillFilePath('../escape.md')).toBe(false);
    expect(isSafeSkillFilePath('.. /.. /.. /evil.txt')).toBe(false);
    expect(isSafeSkillFilePath('foo/.. /evil.txt')).toBe(false);
    expect(isSafeSkillFilePath('.. ./evil.txt')).toBe(false);
    expect(isSafeSkillFilePath('.../evil.txt')).toBe(false);
    expect(isSafeSkillFilePath('. /evil.txt')).toBe(false);
    expect(isSafeSkillFilePath('templates/checklist.md ')).toBe(false);
    expect(isSafeSkillFilePath('templates/checklist.md.')).toBe(false);
    expect(isSafeSkillFilePath('SKILL.md ')).toBe(false);
    expect(isSafeSkillFilePath('SKILL.md.')).toBe(false);
    expect(isSafeSkillFilePath('skill.md /x.md')).toBe(false);
    expect(isSafeSkillFilePath('skill.md./x.md')).toBe(false);
    expect(isSafeSkillFilePath('/etc/passwd')).toBe(false);
    expect(isSafeSkillFilePath('a\\b.md')).toBe(false);
    expect(isSafeSkillFilePath('SKILL.md')).toBe(false);
    expect(isSafeSkillFilePath('skill.md')).toBe(false);
    expect(isSafeSkillFilePath('SKILL.md/x.md')).toBe(false);
    expect(isSafeSkillFilePath('skill.md/nested/a.txt')).toBe(false);
  });

  it('writes runnable scripts (.sh/.py/.js/.ps1) executable on disk while keeping docs non-executable', async () => {
    expect(isExecutableSkillFile('scripts/run.sh')).toBe(true);
    expect(isExecutableSkillFile('scripts/check.py')).toBe(true);
    expect(isExecutableSkillFile('scripts/build.js')).toBe(true);
    expect(isExecutableSkillFile('scripts/setup.ps1')).toBe(true);
    expect(isExecutableSkillFile('references/guide.md')).toBe(false);
    expect(isExecutableSkillFile('LICENSE')).toBe(false);

    const dir = join(await makeTemp('switch-exec-skill-'), 'scripted');
    await writeSkillBundle(dir, {
      name: 'scripted',
      content: '---\nname: scripted\ndescription: Scripted skill\n---\n# Hi\n',
      files: {
        'scripts/run.sh': '#!/bin/sh\necho ok\n',
        'scripts/check.py': '#!/usr/bin/env python3\nprint("ok")\n',
        'scripts/build.js': 'console.log("ok");\n',
        'scripts/setup.ps1': 'Write-Host "ok"\n',
        'references/guide.md': '# Guide\n',
      },
    });
    if (process.platform !== 'win32') {
      for (const script of [
        'scripts/run.sh',
        'scripts/check.py',
        'scripts/build.js',
        'scripts/setup.ps1',
      ]) {
        const st = await lstat(join(dir, ...script.split('/')));
        expect(st.mode & 0o100).toBe(0o100);
        expect(st.mode & 0o222).toBe(0);
      }
      const docStat = await lstat(join(dir, 'references', 'guide.md'));
      expect(docStat.mode & 0o111).toBe(0);
      // Read-only, so an agent with the folder in its workspace can't change it unasked.
      expect(docStat.mode & 0o222).toBe(0);
      expect((await lstat(join(dir, 'SKILL.md'))).mode & 0o222).toBe(0);
    }
  });

  it('parses single-line and multiline descriptions from SKILL.md frontmatter', () => {
    expect(
      parseSkillDescription('---\nname: a\ndescription: Short description.\n---\n# Body')
    ).toBe('Short description.');
    expect(
      parseSkillDescription('---\nname: a\ndescription: >-\n  Line one\n  line two.\n---\n# Body')
    ).toBe('Line one line two.');
    expect(parseSkillDescription('# No frontmatter')).toBe('');
  });

  it('prepares a session-only Claude Code local plugin with multi-file skills, blocks reserved switch, isolates concurrent sessions, and prunes removed ones', async () => {
    const root = await makeTemp('switch-claude-skills-');
    const pluginDir = await prepareClaudeSkillsPlugin(root, 'sess-1', [
      { name: 'switch', content: '# Must be ignored\n' },
      {
        name: 'release-checklist',
        content: '---\nname: release-checklist\ndescription: Release steps\n---\n# Steps\n',
        files: {
          'templates/note.md': 'Template body\n',
          '../evil.txt': 'nope',
          '.. /evil.txt': 'nope',
          'templates/.. /evil.txt': 'nope',
        },
      },
      {
        name: 'triage',
        content: '---\nname: triage\ndescription: Triage\n---\n',
      },
    ]);
    expect(pluginDir).not.toBeNull();
    const pluginDir2 = await prepareClaudeSkillsPlugin(root, 'sess-2', [
      { name: 'triage', content: '# Session 2\n' },
    ]);
    expect(pluginDir2).not.toBe(pluginDir);
    const manifest = JSON.parse(
      await readFile(join(pluginDir!, '.claude-plugin', 'plugin.json'), 'utf8')
    );
    expect(manifest.name).toBe('switch-skills');
    await expect(lstat(join(pluginDir!, 'skills', 'switch'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
    expect(
      await readFile(join(pluginDir!, 'skills', 'release-checklist', 'SKILL.md'), 'utf8')
    ).toContain('# Steps');
    expect(
      await readFile(
        join(pluginDir!, 'skills', 'release-checklist', 'templates', 'note.md'),
        'utf8'
      )
    ).toBe('Template body\n');
    await expect(lstat(join(pluginDir!, 'skills', 'evil.txt'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
    expect((await readdir(join(pluginDir!, 'skills', 'release-checklist'))).sort()).toEqual([
      'SKILL.md',
      'templates',
    ]);
    expect(await readdir(join(pluginDir!, 'skills', 'release-checklist', 'templates'))).toEqual([
      'note.md',
    ]);

    // Removing a skill prunes it; passing empty removes the plugin directory.
    await prepareClaudeSkillsPlugin(root, 'sess-1', [{ name: 'triage', content: '# Updated\n' }]);
    await expect(lstat(join(pluginDir!, 'skills', 'release-checklist'))).rejects.toMatchObject({
      code: 'ENOENT',
    });

    expect(await prepareClaudeSkillsPlugin(root, 'sess-1', [])).toBeNull();
    await expect(lstat(pluginDir!)).rejects.toMatchObject({ code: 'ENOENT' });
    // Session 2's plugin directory is untouched.
    expect(await readFile(join(pluginDir2!, 'skills', 'triage', 'SKILL.md'), 'utf8')).toBe(
      '# Session 2\n'
    );
  });

  it('installs Switch skills into Codex isolated session home without touching ~/.codex, in place of a local skill of the same name', async () => {
    const root = await makeTemp('switch-codex-root-');
    const sourceHome = await makeTemp('switch-codex-source-');
    await mkdir(join(sourceHome, 'skills', 'shared-name'), { recursive: true });
    await writeFile(join(sourceHome, 'skills', 'shared-name', 'SKILL.md'), 'Local user skill');
    const prepare = (skills: Parameters<typeof prepareCodexSessionHome>[0]['skills']) =>
      prepareCodexSessionHome({
        root,
        sessionId: 'sess-1',
        sourceHome,
        config: '',
        defaultSandbox: null,
        sandboxNetwork: false,
        skills,
      });
    // An earlier session linked the local skill in.
    const { home } = await prepare([]);
    expect(await readFile(join(home, 'skills', 'shared-name', 'SKILL.md'), 'utf8')).toBe(
      'Local user skill'
    );

    await prepare([
      { name: 'shared-name', content: 'Switch skill' },
      {
        name: 'switch-only',
        content: '---\nname: switch-only\ndescription: Managed\n---\n# Managed\n',
        files: { 'extra/info.md': 'Extra' },
      },
    ]);
    // The Switch skill takes the name; the local one is left as it was.
    expect(await readFile(join(home, 'skills', 'shared-name', 'SKILL.md'), 'utf8')).toBe(
      'Switch skill'
    );
    expect(await readFile(join(sourceHome, 'skills', 'shared-name', 'SKILL.md'), 'utf8')).toBe(
      'Local user skill'
    );
    expect(await readFile(join(home, 'skills', 'switch-only', 'extra', 'info.md'), 'utf8')).toBe(
      'Extra'
    );
    await expect(lstat(join(sourceHome, 'skills', 'switch-only'))).rejects.toMatchObject({
      code: 'ENOENT',
    });

    // Without Switch skills, the managed ones are pruned and the local one is linked back.
    await prepare([]);
    await expect(lstat(join(home, 'skills', 'switch-only'))).rejects.toMatchObject({
      code: 'ENOENT',
    });
    expect(await readFile(join(home, 'skills', 'shared-name', 'SKILL.md'), 'utf8')).toBe(
      'Local user skill'
    );
  });

  it.each([
    ['the session home', (home: string) => home],
    ['its skills folder', (home: string) => join(home, 'skills')],
    ['skills/switch', (home: string) => join(home, 'skills', 'switch')],
    ['the skill being rewritten', (home: string) => join(home, 'skills', 'zebra-facts')],
  ])(
    'replaces a link planted at %s of a Codex session home rather than acting through it',
    async (_level, at) => {
      const root = await makeTemp('switch-codex-root-');
      const sourceHome = await makeTemp('switch-codex-source-');
      const elsewhere = await makeTemp('elsewhere-');
      await mkdir(join(elsewhere, 'switch'));
      await writeFile(join(elsewhere, 'switch', 'keep.txt'), 'theirs');
      const prepare = () =>
        prepareCodexSessionHome({
          root,
          sessionId: 'sess-link',
          sourceHome,
          config: '',
          defaultSandbox: null,
          sandboxNetwork: false,
          skills: [{ name: 'zebra-facts', content: '# Z' }],
        });
      const { home } = await prepare();
      // The agent swaps that folder for a link, and the session resumes.
      await rm(at(home), { recursive: true, force: true });
      await symlink(elsewhere, at(home));
      await prepare();
      // Replaced by a real folder, or (`skills/switch`) removed.
      expect((await lstat(at(home)).catch(() => null))?.isSymbolicLink() ?? false).toBe(false);
      expect(await readFile(join(home, 'skills', 'zebra-facts', 'SKILL.md'), 'utf8')).toBe('# Z');
      expect(await readdir(elsewhere)).toEqual(['switch']);
      expect(await readdir(join(elsewhere, 'switch'))).toEqual(['keep.txt']);
      expect(await readFile(join(elsewhere, 'switch', 'keep.txt'), 'utf8')).toBe('theirs');
    }
  );

  it('refuses to write a skill through a link put back where its folder was removed', async () => {
    const root = await makeTemp('skill-link-');
    const elsewhere = await makeTemp('elsewhere-');
    await mkdir(join(root, 'skills'));
    // What a racing process leaves between the folder's removal and the write.
    await symlink(elsewhere, join(root, 'skills', 'zebra-facts'));
    await expect(
      writeSkillBundle(join(root, 'skills', 'zebra-facts'), {
        name: 'zebra-facts',
        content: '# Z',
        files: { 'scripts/count.sh': 'echo 42' },
      })
    ).rejects.toThrow();
    expect(await readdir(elsewhere)).toEqual([]);
  });

  it('writes multi-file skills into OpenCode isolated managed-skills directory', async () => {
    const xdg = await makeTemp('switch-opencode-xdg-');
    const configHome = await prepareOpencodeHome(
      { $schema: 'https://opencode.ai/config.json', mcp: {}, permission: {} },
      [
        {
          name: 'release-checklist',
          content: '---\nname: release-checklist\ndescription: Release\n---\n',
          files: { 'templates/notes.md': 'Release notes template' },
        },
      ],
      { XDG_CONFIG_HOME: xdg },
      xdg
    );
    tempDirs.push(configHome);
    expect(
      await readFile(
        join(configHome, 'managed-skills', 'release-checklist', 'templates', 'notes.md'),
        'utf8'
      )
    ).toBe('Release notes template');
  });

  it('writes skills to a session folder for providers without their own, lists each SKILL.md by absolute path, and removes the folder at session end', async () => {
    // Its real path, as the folder is given (Windows can spell a temp path short).
    const root = await realpath(await makeTemp('session-skills-'));
    const prepared = await prepareSessionSkillsDir(root, [
      { name: 'switch', content: '---\nname: switch\ndescription: Shadow\n---\n' },
      {
        name: 'switch-buddy-onboarding',
        content:
          '---\nname: switch-buddy-onboarding\ndescription: Walk a new user through onboarding.\n---\n# Steps\n',
        files: { 'scripts/check.sh': 'echo ok' },
      },
    ]);
    const dir = join(root, 'provider-home', 'switch-skills');
    expect(prepared?.dir).toBe(dir);
    const skillFile = join(dir, 'switch-buddy-onboarding', 'SKILL.md');
    expect(await readFile(skillFile, 'utf8')).toContain('# Steps');
    expect(
      await readFile(join(dir, 'switch-buddy-onboarding', 'scripts', 'check.sh'), 'utf8')
    ).toBe('echo ok');
    const context = buildFallbackSkillsContext(prepared!.written);
    expect(context).toContain(
      `- **switch-buddy-onboarding** — Walk a new user through onboarding. (\`${skillFile}\`)`
    );
    expect(context).not.toContain('**switch**');
    expect(context).not.toContain('# Steps');
    // The read-only files are replaced at the next start and removed at the end.
    await prepareSessionSkillsDir(root, [
      {
        name: 'switch-buddy-onboarding',
        content: '# Again',
        files: { 'scripts/check.sh': 'echo 2' },
      },
    ]);
    expect(await readFile(skillFile, 'utf8')).toBe('# Again');
    await removeSessionSkillsDir(root);
    await expect(lstat(dir)).rejects.toThrow();
    expect(await prepareSessionSkillsDir(root, [])).toBeNull();
    expect(buildFallbackSkillsContext([])).toBeNull();
  });

  it.each([['provider-home'], ['provider-home/switch-skills']])(
    'replaces a link planted at %s rather than writing, reading or removing through it',
    async (planted) => {
      const root = await realpath(await makeTemp('session-skills-link-'));
      const elsewhere = await makeTemp('elsewhere-');
      await writeFile(join(elsewhere, 'keep.txt'), 'mine');
      await mkdir(join(elsewhere, 'switch-skills'));
      await mkdir(dirname(join(root, planted)), { recursive: true });
      await symlink(elsewhere, join(root, planted));
      const linked = join(root, 'provider-home', 'switch-skills');
      expect(await noAskSkillsDir(linked)).toBeNull();
      await removeSessionSkillsDir(root);
      expect((await readdir(elsewhere)).sort()).toEqual(['keep.txt', 'switch-skills']);
      const prepared = await prepareSessionSkillsDir(root, [
        { name: 'zebra-facts', content: '# Z' },
      ]);
      expect(prepared!.dir).toBe(linked);
      expect(await noAskSkillsDir(prepared!.dir)).toBe(linked);
      expect(await readFile(join(linked, 'zebra-facts', 'SKILL.md'), 'utf8')).toBe('# Z');
      expect((await readdir(elsewhere)).sort()).toEqual(['keep.txt', 'switch-skills']);
      expect(await readdir(join(elsewhere, 'switch-skills'))).toEqual([]);
    }
  );

  it.skipIf(process.platform === 'win32')(
    'on Windows takes a skills folder spelled other than its real path, but never one reached through a link',
    async () => {
      const root = await realpath(await makeTemp('no-ask-'));
      await mkdir(join(root, 'switch-skills'));
      await symlink(join(root, 'switch-skills'), join(root, 'linked'));
      const platform = process.platform;
      Object.defineProperty(process, 'platform', { value: 'win32', configurable: true });
      try {
        // A spelling of the same folder (on Windows, `RUNNER~1` for `runneradmin`).
        expect(await noAskSkillsDir(`${join(root, 'switch-skills')}/`)).toBe(
          join(root, 'switch-skills')
        );
        expect(await noAskSkillsDir(join(root, 'linked'))).toBeNull();
      } finally {
        Object.defineProperty(process, 'platform', { value: platform, configurable: true });
      }
      expect(await noAskSkillsDir(`${join(root, 'switch-skills')}/`)).toBeNull();
    }
  );

  it('adds connection skills under a name of Switch’s own, which an attached skill gives way to', () => {
    const clashes: string[] = [];
    const skills = sessionSkills(
      [
        { name: 'github', content: 'attached' },
        { name: 'switch-linear', content: 'attached' },
      ],
      [
        {
          name: 'github',
          content: '---\nname: github\ndescription: "Use gh: carefully"\n---\n\n# GitHub\n',
        },
        { name: 'linear', content: '# Linear\n' },
      ],
      (name) => clashes.push(name)
    );
    expect(skills).toEqual([
      { name: 'github', content: 'attached' },
      {
        name: 'switch-github',
        content: '---\nname: switch-github\ndescription: "Use gh: carefully"\n---\n\n# GitHub\n',
        fromConnection: true,
      },
      {
        name: 'switch-linear',
        content:
          '---\nname: switch-linear\ndescription: How to use the linear connection granted to this agent. Read before acting on linear.\n---\n\n# Linear\n',
        fromConnection: true,
      },
    ]);
    expect(clashes).toEqual(['switch-linear']);
  });

  it('renames a real connection skill without cutting its description short', async () => {
    const github = await readFile(
      new URL(
        '../../../../../core/switch_core/connections/catalog/github/skill/SKILL.md',
        import.meta.url
      ),
      'utf8'
    );
    // As it is in the repository, and as a checkout on Windows may have it.
    const lf = github.replace(/\r\n/g, '\n');
    for (const [content, eol] of [
      [lf, '\n'],
      [lf.replace(/\n/g, '\r\n'), '\r\n'],
    ] as const) {
      const description = parseSkillDescription(content);
      expect(description).toContain('Load before running git or gh against them');
      const renamed = connectionSkill({ name: 'github', content });
      expect(parseSkillDescription(renamed.content)).toBe(description);
      expect(renamed.content).toContain(
        `name: switch-github${eol}description: ${description}${eol}`
      );
      const end = `${eol}---${eol}`;
      expect(renamed.content.slice(renamed.content.indexOf(end))).toBe(
        content.slice(content.indexOf(end))
      );
    }
  });

  it('gives a connection skill one frontmatter naming and describing it, whatever it came with', () => {
    const named = (content: string) => connectionSkill({ name: 'linear', content }).content;
    // A byte-order mark: its own frontmatter, description kept.
    expect(named('\uFEFF---\nname: linear\ndescription: Work in Linear.\n---\n# L\n')).toBe(
      '---\nname: switch-linear\ndescription: Work in Linear.\n---\n# L\n'
    );
    // Not YAML as a whole, but its description line is.
    expect(named('---\nname: [\ndescription: Work in Linear.\n---\n# L\n')).toBe(
      '---\nname: switch-linear\ndescription: Work in Linear.\n---\n# L\n'
    );
    // Empty: a description made from the service.
    expect(named('---\n---\n# L\n')).toBe(
      '---\nname: switch-linear\ndescription: How to use the linear connection granted to this agent. Read before acting on linear.\n---\n# L\n'
    );
  });

  it('closes frontmatter only at a line of its own, not at a line ending in ---', () => {
    const content =
      '---\nname: linear\n# --- settings ---\ndescription: Use this ---\n---\n# Body\n';
    expect(parseSkillDescription(content)).toBe('Use this ---');
    expect(connectionSkill({ name: 'linear', content }).content).toBe(
      '---\nname: switch-linear\n# --- settings ---\ndescription: Use this ---\n---\n# Body\n'
    );
  });

  it('fits a long service name under the prefix, two such names staying apart', () => {
    const long = 'a'.repeat(60);
    const first = connectionSkill({ name: `${long}-one`, content: '# One' }).name;
    const second = connectionSkill({ name: `${long}-two`, content: '# Two' }).name;
    for (const name of [first, second]) {
      expect(name.startsWith('switch-')).toBe(true);
      expect(name.length).toBeLessThanOrEqual(64);
    }
    expect(first).not.toBe(second);
  });

  it('accepts null, undefined, empty, or omitted files in managedSkillSchema', () => {
    expect(
      managedSkillSchema.parse({ name: 'switch-buddy', content: '# Buddy', files: null }).files
    ).toBeUndefined();
    expect(
      managedSkillSchema.parse({ name: 'switch-buddy', content: '# Buddy', files: {} }).files
    ).toBeUndefined();
    expect(
      managedSkillSchema.parse({ name: 'switch-buddy', content: '# Buddy' }).files
    ).toBeUndefined();
    expect(
      managedSkillSchema.parse({
        name: 'switch-buddy',
        content: '# Buddy',
        files: { 'a.md': 'ok' },
      }).files
    ).toEqual({ 'a.md': 'ok' });
  });
});
