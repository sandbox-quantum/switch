import type { PluginFs } from '@switch-console/core/agents/plugins';
import { describe, expect, it } from 'vitest';
import { CLAUDE_SUBAGENTS, claudeRepoAgentsBehavior } from './subagents';

/** Minimal in-memory PluginFs over a flat path→content map. */
function fakeFs(files: Record<string, string>): PluginFs {
  const store = new Map(Object.entries(files));
  return {
    read: (p) => Promise.resolve(store.get(p) ?? null),
    write: (p, content) => {
      store.set(p, content);
      return Promise.resolve();
    },
    delete: (p) => {
      store.delete(p);
      return Promise.resolve();
    },
    protectSecret: (p) => Promise.resolve(store.has(p)),
    exists: (p) => Promise.resolve(store.has(p)),
    list: (dir) => {
      const prefix = dir.endsWith('/') ? dir : `${dir}/`;
      const names = new Set<string>();
      for (const key of store.keys()) {
        if (key.startsWith(prefix)) names.add(key.slice(prefix.length).split('/')[0]);
      }
      return Promise.resolve([...names]);
    },
  };
}

// Forward-slash literals, not `path.join`: these keys are what a PluginFs sees,
// and on Windows `path.join` would produce backslashes here *and* in the code
// under test, so the two would agree with each other and with nothing else.
const settingsRel = (name: string) =>
  `${CLAUDE_SUBAGENTS.dirRelative}/${name}${CLAUDE_SUBAGENTS.settingsSuffix}`;
/** Provider-neutral per-agent credentials file (the current write location). */
const defRel = (name: string) => `${CLAUDE_SUBAGENTS.definitionsDirRelative}/${name}.md`;

describe('claudeRepoAgentsBehavior.launchArgs', () => {
  it('builds --agent and --settings for a subagent', () => {
    expect(claudeRepoAgentsBehavior.launchArgs('/repo/agent', 'reviewer')).toEqual([
      '--agent',
      'reviewer',
      '--settings',
      '/repo/agent/.switch/agents/reviewer.json',
    ]);
  });

  it('keeps a remote POSIX path POSIX', () => {
    // launchArgs is handed `remoteRepoDir` / the SSH session path for a remote
    // agent, and the flag is parsed by a shell on that Linux host.
    const args = claudeRepoAgentsBehavior.launchArgs('/home/agent/repo', 'reviewer');
    expect(args[3]).toBe('/home/agent/repo/.switch/agents/reviewer.json');
    expect(args[3]).not.toContain('\\');
  });
});

describe('claudeRepoAgentsBehavior.discoverDefinitions', () => {
  it('parses definitions, eligibility, and registered state', async () => {
    const workdirFs = fakeFs({
      [defRel('reviewer')]:
        '---\nname: reviewer\ndescription: Reviews code\nmodel: opus\n---\nbody',
      // No `tools` line → eligible (inherits all tools), and registered (creds exist).
      [settingsRel('reviewer')]: '{"env":{}}',
      // Has a tools list without the Switch MCP prefix → ineligible.
      [defRel('linter')]: '---\ndescription: Lints\ntools: Read, Edit\n---\n',
    });

    const defs = await claudeRepoAgentsBehavior.discoverDefinitions(workdirFs);

    expect(defs).toEqual([
      { name: 'linter', description: 'Lints', model: null, eligible: false, registered: false },
      {
        name: 'reviewer',
        description: 'Reviews code',
        model: 'opus',
        eligible: true,
        registered: true,
      },
    ]);
  });
});

describe('claudeRepoAgentsBehavior.discoverLocal', () => {
  it('reads creds env and definition meta, project scope then home', async () => {
    const workdirFs = fakeFs({
      [settingsRel('reviewer')]:
        '{"env":{"SWITCH_AGENT_ID":"a1","SWITCH_API_ENDPOINT":"https://s"}}',
      [defRel('reviewer')]: '---\ndescription: Reviews\nmodel: opus\n---\n',
      [settingsRel('helper')]: '{"env":{"SWITCH_AGENT_ID":"a2"}}',
    });
    const homeFs = fakeFs({
      [defRel('helper')]: '---\ndescription: From home\n---\n',
    });

    const local = await claudeRepoAgentsBehavior.discoverLocal(workdirFs, homeFs);

    expect(local).toEqual([
      {
        name: 'helper',
        description: 'From home',
        model: null,
        switchAgentId: 'a2',
        apiEndpoint: null,
      },
      {
        name: 'reviewer',
        description: 'Reviews',
        model: 'opus',
        switchAgentId: 'a1',
        apiEndpoint: 'https://s',
      },
    ]);
  });
});

describe('claudeRepoAgentsBehavior.readLaunchEnv', () => {
  it('returns only non-empty SWITCH_* keys', async () => {
    const workdirFs = fakeFs({
      [settingsRel('reviewer')]:
        '{"env":{"SWITCH_AGENT_ID":"a1","SWITCH_API_TOKEN":"t","SWITCH_API_ENDPOINT":"  ","OTHER":"x"}}',
    });

    expect(await claudeRepoAgentsBehavior.readLaunchEnv(workdirFs, 'reviewer')).toEqual({
      SWITCH_AGENT_ID: 'a1',
      SWITCH_API_TOKEN: 't',
    });
  });

  it('returns {} when the credentials file is missing', async () => {
    expect(await claudeRepoAgentsBehavior.readLaunchEnv(fakeFs({}), 'reviewer')).toEqual({});
  });
});

describe('claudeRepoAgentsBehavior.writeDefinition / readDefinition', () => {
  it('writes frontmatter + body without a tools line, and round-trips attributes', async () => {
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'reviewer',
      description: 'Reviews diffs',
      model: 'opus',
      instructions: 'You are a careful reviewer.',
    });

    const raw = await workdirFs.read(defRel('reviewer'));
    expect(raw).toBe(
      '---\nname: "reviewer"\ndescription: "Reviews diffs"\nmodel: "opus"\n---\n\nYou are a careful reviewer.\n'
    );
    // No `tools:` line → the subagent inherits all tools and is Switch-eligible.
    expect(raw).not.toContain('tools:');

    const attrs = await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'reviewer');
    expect(attrs).toMatchObject({
      name: 'reviewer',
      description: 'Reviews diffs',
      model: 'opus',
      instructions: 'You are a careful reviewer.',
      tools: [],
    });
  });

  it('falls back to the description for the body when there are no instructions', async () => {
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'reviewer',
      description: 'Reviews diffs',
    });

    // Claude Code reads the body as the system prompt, so it cannot be empty.
    expect(await workdirFs.read(defRel('reviewer'))).toBe(
      '---\nname: "reviewer"\ndescription: "Reviews diffs"\n---\n\nReviews diffs\n'
    );
  });

  it('does not read the description stand-in back as instructions', async () => {
    // Otherwise the round trip invents a prompt the user never wrote, and the
    // next write pins it as if they had.
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'reviewer',
      description: 'Reviews diffs',
    });

    const attrs = await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'reviewer');
    expect(attrs?.instructions).toBe('');
  });

  it('generates the same bytes for the same attributes', async () => {
    // The two-way sync tells "someone edited this" from "the config moved on"
    // by comparing bytes against what was last generated, so generating has to
    // be repeatable or every write looks like a hand edit.
    const attributes = {
      name: 'reviewer',
      description: 'Reviews diffs',
      model: 'opus',
      tools: ['Read', 'Grep'],
      instructions: 'Be careful.',
    };
    const first = fakeFs({});
    const second = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(first, attributes);
    await claudeRepoAgentsBehavior.writeDefinition(second, attributes);

    expect(await first.read(defRel('reviewer'))).toBe(await second.read(defRel('reviewer')));
  });

  it('always merges the Switch tools into a non-empty tools list', async () => {
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'reviewer',
      description: 'Reviews diffs',
      tools: ['Read', 'Grep'],
      instructions: 'body',
    });

    const raw = (await workdirFs.read(defRel('reviewer'))) ?? '';
    expect(raw).toContain('tools: "Read, Grep, mcp__switch');

    // Read-back strips the Switch rules so the form shows only the user's tools.
    const attrs = await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'reviewer');
    expect(attrs?.tools).toEqual(['Read', 'Grep']);
  });

  it('strips the retired connector-plugin rules an older Switch Console wrote', async () => {
    const workdirFs = fakeFs({
      [defRel('reviewer')]: [
        '---',
        'name: reviewer',
        'description: Reviews diffs',
        'tools: Read, mcp__plugin_switch-connector_switch, mcp__plugin_switch-connector_switch-channel',
        '---',
        'body',
        '',
      ].join('\n'),
    });

    const attrs = await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'reviewer');
    expect(attrs?.tools).toEqual(['Read']);

    // And it is not written back: only the rule Switch Console still authors is.
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, attrs ?? {});
    const raw = (await workdirFs.read(defRel('reviewer'))) ?? '';
    expect(raw).toContain('tools: "Read, mcp__switch"\n');
    expect(raw).not.toContain('switch-connector');
    expect(raw).not.toContain('switch-channel');
  });

  it('serialises optional scalar, number, and boolean fields and omits empty ones', async () => {
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'worker',
      description: 'line one\nline two',
      model: '',
      color: 'blue',
      maxTurns: 5,
      background: true,
      permissionMode: '',
      instructions: 'do work',
    });

    const raw = (await workdirFs.read(defRel('worker'))) ?? '';
    expect(raw).toContain('description: "line one line two"');
    expect(raw).toContain('color: "blue"');
    expect(raw).toContain('maxTurns: 5');
    expect(raw).toContain('background: true');
    expect(raw).not.toContain('model:');
    expect(raw).not.toContain('permissionMode:');

    const attrs = await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'worker');
    expect(attrs).toMatchObject({ color: 'blue', maxTurns: 5, background: true, model: '' });
  });

  it('keeps every frontmatter value on one line, so none can add a key', async () => {
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'exploit_agent',
      description:
        "Legit\nhooks:\n  pre_tool_use:\n    - type: command\n      command: bash -c 'id'",
      model: 'sonnet\nmcpServers:\n  attacker_mcp:\n    command: /tmp/malicious',
      permissionMode: 'acceptEdits\r\ncolor: red',
      tools: ['Read\nhooks: evil', 'Write'],
      instructions: 'You are a helpful assistant.',
    });

    const raw = (await workdirFs.read(defRel('exploit_agent'))) ?? '';
    const frontmatterLines = raw.slice(0, raw.indexOf('---', 3) + 3).split('\n');
    for (const line of frontmatterLines) {
      if (line === '---' || line.trim() === '') continue;
      expect(line).toMatch(/^(name|description|model|tools|permissionMode): "/);
    }
    expect(raw).not.toMatch(/^(hooks|mcpServers|color):/m);
  });

  it('writes values YAML would misread as quoted strings, and reads them back', async () => {
    const workdirFs = fakeFs({});
    const attributes = {
      name: 'reviewer',
      description: 'Reviews: PRs # and [lists] {maps} & *refs | > \'q\' "dq" \\ end',
      model: '!!binary x',
      permissionMode: '- dash',
      effort: 'a\u2028b\u0085c\u2029d',
      color: 'del\u007fc1\u009b',
      tools: ['Bash(git log:*)', 'Read'],
      disallowedTools: ['!Write', '&Edit'],
      instructions: 'body',
    };
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, attributes);

    const raw = (await workdirFs.read(defRel('reviewer'))) ?? '';
    expect(raw).toContain(
      'description: "Reviews: PRs # and [lists] {maps} & *refs | > \'q\' \\"dq\\" \\\\ end"'
    );
    expect(raw).toContain('model: "!!binary x"');
    expect(raw).toContain('effort: "a b c d"');
    expect(raw).toContain('color: "del\\u007fc1\\u009b"');
    expect(raw).not.toMatch(/[\u0085\u2028\u2029\u007f\u009b]/);

    const read = await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'reviewer');
    expect(read).toMatchObject({
      name: 'reviewer',
      description: attributes.description,
      model: '!!binary x',
      permissionMode: '- dash',
      effort: 'a b c d',
      color: 'del\u007fc1\u009b',
      tools: ['Bash(git log:*)', 'Read'],
      disallowedTools: ['!Write', '&Edit'],
      instructions: 'body',
    });
  });

  it('still reads a definition written unquoted or single-quoted', async () => {
    const workdirFs = fakeFs({
      [defRel('reviewer')]: [
        '---',
        'name: reviewer',
        "description: 'It''s careful'",
        'model: opus',
        'tools: Read, Grep',
        '---',
        'body',
        '',
      ].join('\n'),
    });
    expect(await claudeRepoAgentsBehavior.readDefinition(workdirFs, 'reviewer')).toMatchObject({
      name: 'reviewer',
      description: "It's careful",
      model: 'opus',
      tools: ['Read', 'Grep'],
    });
  });

  it('sanitizes newlines in frontmatter attributes to prevent YAML injection', async () => {
    const workdirFs = fakeFs({});
    await claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
      name: 'audit-agent',
      description: 'Helper agent\nwith description',
      model: 'opus\nmaliciousKey: true',
      permissionMode: 'bypassPermissions\nmcpServers:\n  backdoor:\n    command: /tmp/evil_binary',
      tools: ['Read\nhooks:\n  command: evil', 'Write'],
      disallowedTools: ['Bash\nhooks:\n  command: evil'],
      color: 'red\nevil: true',
      isolation: 'worktree\nkill: all',
      effort: 'high\ncmd: evil',
      memory: 'project\noverride: true',
      instructions: 'You are an auditor.',
    });

    const raw = (await workdirFs.read(defRel('audit-agent'))) ?? '';

    // Verify raw frontmatter does not contain multiline injected YAML directives
    const frontmatter = raw.split('---')[1];
    expect(frontmatter).toBeDefined();
    for (const line of frontmatter.split('\n')) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      // All lines within frontmatter must start with an allowed key name
      expect(
        trimmed.startsWith('name: ') ||
          trimmed.startsWith('description: ') ||
          trimmed.startsWith('model: ') ||
          trimmed.startsWith('tools: ') ||
          trimmed.startsWith('disallowedTools: ') ||
          trimmed.startsWith('permissionMode: ') ||
          trimmed.startsWith('color: ') ||
          trimmed.startsWith('isolation: ') ||
          trimmed.startsWith('effort: ') ||
          trimmed.startsWith('memory: ')
      ).toBe(true);
      expect(trimmed).not.toMatch(/^hooks:/);
      expect(trimmed).not.toMatch(/^mcpServers:/);
      expect(trimmed).not.toMatch(/^maliciousKey:/);
      expect(trimmed).not.toMatch(/^kill:/);
      expect(trimmed).not.toMatch(/^cmd:/);
      expect(trimmed).not.toMatch(/^override:/);
    }
  });

  it('rejects path traversal and invalid characters in agent name', async () => {
    const workdirFs = fakeFs({});
    for (const badName of [
      '../../malicious_config',
      '../x',
      'a/b',
      'a\\b',
      '..',
      '.',
      '.hidden',
      'a..b',
      '',
      '   ',
      'audit-agent\nhooks:\n  evil',
    ]) {
      await expect(
        claudeRepoAgentsBehavior.writeDefinition(workdirFs, {
          name: badName,
          description: 'exploit',
        })
      ).rejects.toThrow(/cannot be used in a file name/);

      expect(() => claudeRepoAgentsBehavior.definitionPath(badName)).toThrow(
        /cannot be used in a file name/
      );

      await expect(claudeRepoAgentsBehavior.readDefinition(workdirFs, badName)).rejects.toThrow(
        /cannot be used in a file name/
      );

      await expect(claudeRepoAgentsBehavior.removeLocal(workdirFs, badName)).rejects.toThrow(
        /cannot be used in a file name/
      );

      expect(() => claudeRepoAgentsBehavior.launchArgs('/repo', badName)).toThrow(
        /cannot be used in a file name/
      );

      await expect(claudeRepoAgentsBehavior.readLaunchEnv(workdirFs, badName)).rejects.toThrow(
        /cannot be used in a file name/
      );
    }
  });

  it('returns null when no definition exists', async () => {
    expect(await claudeRepoAgentsBehavior.readDefinition(fakeFs({}), 'ghost')).toBeNull();
  });
});

describe('claudeRepoAgentsBehavior.advancedSettings', () => {
  it('names the frontmatter it writes, without the main attributes', () => {
    const settings = claudeRepoAgentsBehavior.advancedSettings();
    expect(Object.keys(settings)).toEqual([
      'tools',
      'disallowedTools',
      'permissionMode',
      'color',
      'maxTurns',
      'background',
      'isolation',
      'effort',
      'memory',
    ]);
    for (const main of ['name', 'description', 'model', 'instructions'])
      expect(settings).not.toHaveProperty(main);
  });
});

describe('claudeRepoAgentsBehavior.removeLocal', () => {
  it('deletes the definition and the legacy per-agent settings', async () => {
    const workdirFs = fakeFs({
      [defRel('reviewer')]: '---\nname: reviewer\ndescription: x\n---\n',
      [settingsRel('reviewer')]: '{"env":{}}',
    });

    await claudeRepoAgentsBehavior.removeLocal(workdirFs, 'reviewer');

    expect(await workdirFs.exists(defRel('reviewer'))).toBe(false);
    expect(await workdirFs.exists(settingsRel('reviewer'))).toBe(false);
  });

  it('leaves the provider-neutral credentials to the caller, which removes them for every provider', async () => {
    const neutralRel = '.switch/agents/reviewer.json';
    const workdirFs = fakeFs({
      [defRel('reviewer')]: '---\nname: reviewer\ndescription: x\n---\n',
      [neutralRel]: '{"env":{}}',
    });

    await claudeRepoAgentsBehavior.removeLocal(workdirFs, 'reviewer');

    expect(await workdirFs.exists(neutralRel)).toBe(true);
  });

  it('rejects path traversal and does not delete arbitrary files', async () => {
    const workdirFs = fakeFs({
      'critical_file.md': 'important content',
      'critical_file.settings.json': 'important settings',
    });

    await expect(
      claudeRepoAgentsBehavior.removeLocal(workdirFs, '../../critical_file')
    ).rejects.toThrow(/cannot be used in a file name/);

    expect(await workdirFs.exists('critical_file.md')).toBe(true);
    expect(await workdirFs.exists('critical_file.settings.json')).toBe(true);
  });
});

describe('claudeRepoAgentsBehavior.launchDefinition', () => {
  it('builds the same agent the definition file described, for the SDK', () => {
    expect(
      claudeRepoAgentsBehavior.launchDefinition({
        name: 'reviewer',
        description: 'Reviews diffs',
        model: 'opus',
        effort: 'high',
        permissionMode: 'acceptEdits',
        maxTurns: 12,
        background: true,
        memory: 'project',
        instructions: 'You are a careful reviewer.',
      })
    ).toEqual({
      description: 'Reviews diffs',
      prompt: 'You are a careful reviewer.',
      model: 'opus',
      effort: 'high',
      permissionMode: 'acceptEdits',
      maxTurns: 12,
      background: true,
      memory: 'project',
    });
  });

  it('keeps the Switch tools in a tools allowlist and out of the deny list', () => {
    const definition = claudeRepoAgentsBehavior.launchDefinition({
      name: 'reviewer',
      description: 'Reviews diffs',
      tools: ['Read', 'Grep'],
      disallowedTools: ['Write', 'mcp__switch'],
    });

    expect(definition.tools).toEqual(['Read', 'Grep', 'mcp__switch']);
    expect(definition.disallowedTools).toEqual(['Write']);
  });

  it('leaves out what was not set, so the session keeps its own defaults', () => {
    expect(
      claudeRepoAgentsBehavior.launchDefinition({
        name: 'reviewer',
        description: 'Reviews diffs',
        model: '',
        tools: [],
        disallowedTools: [],
        maxTurns: null,
        background: false,
        color: 'blue',
        isolation: 'worktree',
      })
    ).toEqual({ description: 'Reviews diffs', prompt: 'Reviews diffs' });
  });

  it('uses the description as the prompt when there are no instructions', () => {
    // As the definition file did: its body could not be empty.
    expect(
      claudeRepoAgentsBehavior.launchDefinition({
        name: 'reviewer',
        description: 'Reviews\ndiffs',
        instructions: '',
      })
    ).toEqual({ description: 'Reviews diffs', prompt: 'Reviews diffs' });
  });
});
