import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { afterEach, expect, it } from 'vitest';
import { applySkillPrecedence, skillFolders, skillPrecedenceContext } from './skill-precedence';

const roots: string[] = [];
afterEach(async () => {
  for (const root of roots.splice(0)) await rm(root, { recursive: true, force: true });
});

async function skill(dir: string, name: string): Promise<void> {
  await mkdir(join(dir, name), { recursive: true });
  await writeFile(join(dir, name, 'SKILL.md'), `# ${name}`);
}

it('puts a repository skill first, then the Switch skill, then one in the home folders, for every provider', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-precedence-'));
  roots.push(root);
  const cwd = join(root, 'repo');
  const env = { HOME: join(root, 'home'), XDG_CONFIG_HOME: join(root, 'home', '.config') };
  // Where each provider's repository and home skills are, as `skillFolders` gives them.
  const cases: Array<[string, string, string, boolean]> = [
    ['claude', '.claude/skills', '.claude/skills', true],
    ['codex', '.agents/skills', '.agents/skills', true],
    ['codex', '.codex/skills', '.codex/skills', false],
    ['opencode', '.opencode/skills', '.config/opencode/skills', false],
    ['opencode', '.agents/skills', '.claude/skills', true],
    ['opencode', '.opencode/skills', '.agents/skills', true],
    ['cursor', '.agents/skills', '.agents/skills', true],
    ['pi', '.pi/skills', '.pi/agent/skills', true],
    ['cursor', '.cursor/skills', '.codex/skills', true],
    ['goose', '.goose/skills', '.config/goose/skills', true],
    ['droid', '.factory/skills', '.factory/skills', true],
    ['copilot', '.github/skills', '.copilot/skills', true],
    ['junie', '.junie/skills', '.junie/skills', true],
    ['mistral-vibe', '.vibe/skills', '.vibe/skills', true],
    ['qwen', '.qwen/skills', '.qwen/skills', true],
    ['deepseek-harness', '.dsh/skills', '.dsh/skills', true],
    ['antigravity', '.agent/skills', '.agents/skills', true],
  ];
  for (const [provider, repoDir, homeDir, homeShown] of cases) {
    await rm(root, { recursive: true, force: true });
    await skill(join(cwd, repoDir), 'in-repo');
    await skill(join(env.HOME, homeDir), 'in-home');
    const logged: string[] = [];
    const precedence = await applySkillPrecedence(
      [
        { name: 'in-repo', content: 'Switch' },
        { name: 'in-home', content: 'Switch' },
        { name: 'only-switch', content: 'Switch' },
        { name: 'switch', content: 'Switch' },
      ],
      skillFolders(provider, cwd, { ...env, CODEX_HOME: join(env.HOME, '.codex') }),
      (message) => logged.push(message)
    );
    const label = `${provider} ${repoDir} ${homeDir}`;
    expect(
      precedence.skills.map((s) => s.name),
      label
    ).toEqual(['in-home', 'only-switch', 'switch']);
    expect(precedence.repo, label).toEqual([
      { name: 'in-repo', path: join(cwd, repoDir, 'in-repo', 'SKILL.md') },
    ]);
    expect(precedence.home, label).toEqual(
      homeShown ? [{ name: 'in-home', path: join(env.HOME, homeDir, 'in-home', 'SKILL.md') }] : []
    );
    expect(logged, label).toHaveLength(2);
  }
});

it('tells the agent about a copy it can see, even when another of the person’s is hidden', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-precedence-'));
  roots.push(root);
  const home = join(root, 'home');
  await skill(join(home, '.codex', 'skills'), 'notes');
  await skill(join(home, '.agents', 'skills'), 'notes');
  const precedence = await applySkillPrecedence(
    [{ name: 'notes', content: 'Switch' }],
    skillFolders('codex', join(root, 'repo'), { HOME: home, CODEX_HOME: join(home, '.codex') }),
    () => undefined
  );
  expect(precedence.home).toEqual([
    { name: 'notes', path: join(home, '.agents', 'skills', 'notes', 'SKILL.md') },
  ]);
});

it('reads a relative or ~ home the way Qwen Code and DeepSeek Harness do', () => {
  const env = { HOME: '/home/a', QWEN_HOME: 'state/qwen', DSH_HOME: '~/dsh', DSH_AGENTS_HOME: '~' };
  expect(skillFolders('qwen', '/repo', env).home[0]!.dir).toBe(
    resolve('/repo', 'state', 'qwen', 'skills')
  );
  expect(skillFolders('deepseek-harness', '/repo', env).home.map((folder) => folder.dir)).toEqual([
    join('/home/a', 'dsh', 'skills'),
    join('/home/a', 'skills'),
  ]);
});

it('keeps a connection’s skill even where another has its very name, and says where Switch’s copy is', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-precedence-'));
  roots.push(root);
  const cwd = join(root, 'repo');
  await skill(join(cwd, '.github', 'skills'), 'switch-github');
  const precedence = await applySkillPrecedence(
    [{ name: 'switch-github', content: 'Switch', fromConnection: true }],
    skillFolders('copilot', cwd, { HOME: join(root, 'home') }),
    () => undefined
  );
  expect(precedence.skills.map((s) => s.name)).toEqual(['switch-github']);
  expect(precedence.repo).toEqual([]);
  expect(
    skillPrecedenceContext(precedence, (name) => ({ path: `/session/skills/${name}/SKILL.md` }))
  ).toContain('open `/session/skills/switch-github/SKILL.md` with your file-read tool');
});

it('counts a folder that is the person’s home as theirs, not the repository’s', async () => {
  const root = await mkdtemp(join(tmpdir(), 'skill-precedence-'));
  roots.push(root);
  const home = join(root, 'home');
  await skill(join(home, '.claude', 'skills'), 'notes');
  // A dotfiles repository at home, and a folder under it that is in no repository of its own.
  await mkdir(join(home, '.git'), { recursive: true });
  await mkdir(join(home, 'scratch'), { recursive: true });
  for (const cwd of [home, join(home, 'scratch')]) {
    const precedence = await applySkillPrecedence(
      [{ name: 'notes', content: 'Switch' }],
      skillFolders('claude', cwd, { HOME: home }),
      () => undefined
    );
    expect(
      precedence.skills.map((s) => s.name),
      cwd
    ).toEqual(['notes']);
    expect(precedence.repo, cwd).toEqual([]);
    expect(
      precedence.home.map((clash) => clash.name),
      cwd
    ).toEqual(['notes']);
  }
});

it('tells the agent which skill to use, and where Switch’s copy is, without the person’s own paths', () => {
  expect(
    skillPrecedenceContext(
      {
        skills: [],
        repo: [{ name: 'deploy', path: '/repo/.claude/skills/deploy/SKILL.md' }],
        home: [{ name: 'notes', path: '/home/a/.claude/skills/notes/SKILL.md' }],
      },
      (name) => ({ path: `/session/skills/${name}/SKILL.md` })
    )
  ).toBe(
    [
      '## Skills with the same name',
      '',
      "- This repository has its own skill deploy (`/repo/.claude/skills/deploy/SKILL.md`), so the Switch skill deploy isn't loaded. Use the repository's.",
      "- You have your own skill named notes, as does Switch. Use Switch's: open `/session/skills/notes/SKILL.md` with your file-read tool, rather than loading notes with a skill tool, which may give you your own.",
    ].join('\n')
  );
  expect(
    skillPrecedenceContext(
      { skills: [], repo: [], home: [{ name: 'notes', path: '/home/a/x' }] },
      (name) => ({ name: `switch-skills:${name}` })
    )
  ).toContain("Use Switch's, `switch-skills:notes`.");
  expect(
    skillPrecedenceContext({ skills: [], repo: [], home: [] }, () => ({ path: '' }))
  ).toBeNull();
});
