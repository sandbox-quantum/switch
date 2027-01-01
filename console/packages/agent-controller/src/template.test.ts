import { controllerConnectionId, sharedConfigSchema } from '@switch-console/agent-providers';
import { sessionLaunchConfig } from '@switch-console/plugins/agents';
import { SWITCH_SKILL_CONTEXT, SWITCH_SKILL_FILE } from '@switch-console/plugins/switch-skill';
import { describe, expect, it } from 'vitest';
import { modelLoginOf } from './reconcile';
import { PROVIDERS } from './schemas';
import {
  advancedConfigDefinitionProblem,
  buildWatcherTemplate,
  watcherSessionId,
} from './template';

const definition = {
  name: 'scout',
  model: null,
  advanced_config: {},
  instructions: 'Review pull requests.',
  auto_approve: false,
  auto_mode: false,
};

describe('buildWatcherTemplate', () => {
  it.each(PROVIDERS)(
    "carries a %s agent's definition for each room where it has settings of its own",
    (provider) => {
      const template = buildWatcherTemplate({
        agentId: 'agent-1',
        provider,
        definition: {
          ...definition,
          model: 'fable',
          room_settings: {
            'room-1': { model: 'opus', instructions: 'Review security changes carefully.' },
          },
        },
        cwd: '/work/scout',
        credentialsPath: '/data/agents/agent-1/credentials.json',
        binaryPath: `/usr/bin/${provider}`,
      });
      expect(sharedConfigSchema.safeParse(template).success).toBe(true);
      const room = template.rooms?.['room-1'];
      expect(room?.model?.id).not.toBe(template.start.input.model?.id);
      expect(room?.instructions).toContain('Review pull requests.');
      expect(room?.instructions).toContain('Review security changes carefully.');
    }
  );

  it('attaches the local-app MCP servers Console published for this machine', () => {
    const spec = {
      transport: 'http' as const,
      url: 'http://127.0.0.1:1234/mcp',
      headers: { Authorization: 'Bearer token' },
    };
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition,
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: '/usr/bin/claude',
      localAppMcp: {
        mcpServers: { switch_blender: spec, switch_blender_guarded: spec },
        connectorMcpServers: ['switch_blender_guarded'],
      },
    });
    expect(sharedConfigSchema.safeParse(template).success).toBe(true);
    expect(template.start.input.mcpServers).toEqual({
      switch_blender: spec,
      switch_blender_guarded: spec,
    });
    expect(template.start.input.connectorMcpServers).toEqual(['switch_blender_guarded']);
  });

  it('carries the context size to compact early at, for the agent and for a room of its own, to the host and not the provider', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition: {
        ...definition,
        advanced_config: { effort: 'high', compactAtTokens: 150000 },
        room_settings: {
          'room-1': { advanced_config: { compactAtTokens: 90000 } },
          'room-2': { instructions: 'Be brief.' },
        },
      },
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: '/usr/bin/claude',
    });
    expect(sharedConfigSchema.safeParse(template).success).toBe(true);
    expect(template.compactAtTokens).toBe(150000);
    expect(template.rooms?.['room-1']?.compactAtTokens).toBe(90000);
    expect(template.rooms?.['room-2']?.compactAtTokens).toBe(150000);
    expect(JSON.stringify(template.start.input.agentDefinition)).not.toContain('compactAtTokens');
    expect(
      advancedConfigDefinitionProblem('claude', {
        ...definition,
        advanced_config: { compactAtTokens: 150000 },
      })
    ).toBeNull();
  });

  it('leaves compaction to the provider when the agent sets no size to compact early at', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition,
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: '/usr/bin/claude',
    });
    expect(template).not.toHaveProperty('compactAtTokens');
  });

  it('carries no room definitions for an agent with no settings of its own in any room', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition,
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: '/usr/bin/claude',
    });
    expect(template).not.toHaveProperty('rooms');
  });

  it.each([
    ['claude', 'steer'],
    ['codex', 'steer'],
    ['opencode', 'steer'],
    ['cursor', 'queue'],
    ['antigravity', 'steer'],
  ] as const)('advertises what %s does with a message sent mid-turn', (provider, input) => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider,
      definition,
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: `/usr/bin/${provider}`,
    });
    expect(template.session.capabilities.input).toBe(input);
  });

  it('advertises queueing for an Antigravity agent on the retired antigravity-acp runtime', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'antigravity',
      definition,
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: '/home/u/.local/bin/antigravity-acp',
    });
    expect(template.session.capabilities.input).toBe('queue');
  });

  it.each(PROVIDERS)('builds a configuration the shared host accepts for %s', (provider) => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider,
      definition,
      cwd: '/work/scout',
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: `/usr/bin/${provider}`,
    });
    expect(sharedConfigSchema.safeParse(template).success).toBe(true);
    expect(template.session).toMatchObject({
      sessionId: watcherSessionId('agent-1'),
      agentId: 'agent-1',
      provider,
      status: 'starting',
    });
    expect(template.start.provider).toBe(provider);
    expect(template.start.input).toMatchObject({
      sessionId: watcherSessionId('agent-1'),
      cwd: '/work/scout',
      runtimeMode: 'approval-required',
      env: {},
      mcpServers: {},
    });
    expect(template.start.input.model).toBeUndefined();
    expect(template.roomConnection).toEqual({ connectionId: controllerConnectionId('agent-1') });
    expect(template.execution).toMatchObject({
      credentialsPath: '/data/agents/agent-1/credentials.json',
      binaryPath: `/usr/bin/${provider}`,
      codexConfig: provider === 'codex' ? 'developer_instructions = "Review pull requests."\n' : '',
    });
    if (provider === 'codex') expect(template.execution!.defaultCodexSandbox).toBe(true);
    else expect(template.execution).not.toHaveProperty('defaultCodexSandbox');
    expect(template.execution!.inheritEnv).toEqual(
      expect.arrayContaining(['PATH', 'HOME', 'ANTHROPIC_API_KEY', 'OPENAI_API_KEY'])
    );
    if (provider === 'opencode') {
      expect(template.execution!.skill).toBe(SWITCH_SKILL_FILE);
      expect(template.execution!.context).toBe('Review pull requests.');
    } else {
      expect(template.execution!.skill).toBe('');
      expect(template.execution!.context).toBe(`${SWITCH_SKILL_CONTEXT}\n\nReview pull requests.`);
    }
  });

  it('runs an auto-approving agent with full access, on its model', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition: {
        name: 'scout',
        model: 'opus',
        advanced_config: {},
        instructions: '',
        auto_approve: true,
        auto_mode: false,
      },
      cwd: '/work/scout',
      credentialsPath: '/data/c.json',
      binaryPath: null,
    });
    expect(template.start.input.runtimeMode).toBe('full-access');
    expect(template.start.input.model).toEqual({ id: 'opus' });
    expect(template.execution).not.toHaveProperty('binaryPath');
    expect(template.execution!.context).toBe(SWITCH_SKILL_CONTEXT);
  });

  it.each(PROVIDERS)(
    'runs %s in auto mode, which bypass wins over, leaving Codex’s sandbox to its host',
    (provider) => {
      const build = (auto_approve: boolean) =>
        buildWatcherTemplate({
          agentId: 'agent-1',
          provider,
          definition: { ...definition, auto_approve, auto_mode: true },
          cwd: '/work/scout',
          credentialsPath: '/data/c.json',
          binaryPath: null,
        });
      const auto = build(false);
      expect(sharedConfigSchema.safeParse(auto).success).toBe(true);
      expect(auto.start.input.runtimeMode).toBe('auto');
      expect(build(true).start.input.runtimeMode).toBe('full-access');
      if (provider === 'codex') {
        // The default is applied on the host, under any sandbox_mode its own
        // Codex configuration names (`prepareCodexSessionHome`).
        expect(auto.execution!.codexConfig).not.toContain('sandbox_mode');
        expect(build(true).execution!.codexConfig).not.toContain('sandbox_mode');
        expect(build(true).execution!.defaultCodexSandbox).toBe(true);
      }
    }
  );

  it('applies a Codex agent’s advanced configuration as Console does: model options and profile', () => {
    const advanced = {
      model: 'gpt-5.5',
      advancedConfig: { effort: 'high', verbosity: 'low', webSearch: 'true' },
    };
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'codex',
      definition: {
        name: 'scout',
        model: advanced.model,
        advanced_config: advanced.advancedConfig,
        instructions: 'Review pull requests.',
        auto_approve: false,
        auto_mode: false,
      },
      cwd: '/work/scout',
      credentialsPath: '/data/c.json',
      binaryPath: null,
    });
    const console = sessionLaunchConfig({
      provider: 'codex',
      slug: 'scout',
      description: '',
      cwd: '/work/scout',
      instructions: 'Review pull requests.',
      ...advanced,
    });
    expect(template.start.input.model).toEqual({ id: 'gpt-5.5', options: { effort: 'high' } });
    expect(template.execution!.codexConfig).toBe(console.codexConfig);
    expect(template.execution!.codexConfig).toContain('model_verbosity = "low"');
    expect(template.execution!.codexConfig).toContain('web_search = "live"');
    expect(template.start.input).not.toHaveProperty('agentDefinition');
  });

  it('runs a Claude Code agent as the definition its advanced configuration amounts to', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition: {
        name: 'scout',
        model: 'opus',
        advanced_config: {
          tools: ['Read'],
          permissionMode: 'plan',
          maxTurns: 5,
          isolation: 'worktree',
          effort: 'max',
        },
        instructions: 'Review pull requests.',
        auto_approve: false,
        auto_mode: false,
      },
      cwd: '/work/scout',
      credentialsPath: '/data/c.json',
      binaryPath: null,
    });
    expect(template.start.input.model).toEqual({ id: 'opus', options: { effort: 'max' } });
    expect(template.start.input.agentName).toBe('scout');
    expect(template.start.input.agentDefinition).toEqual({
      description: 'scout',
      prompt: 'Review pull requests.',
      model: 'opus',
      tools: ['Read', 'mcp__switch'],
      permissionMode: 'plan',
      maxTurns: 5,
      effort: 'max',
    });
    expect(template.execution).not.toHaveProperty('agentDefinition');
  });

  it('gives an OpenCode agent its variant with the model', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'opencode',
      definition: {
        name: 'scout',
        model: 'anthropic/claude-sonnet-4-5',
        advanced_config: { variant: 'high', temperature: 0.2 },
        instructions: '',
        auto_approve: false,
        auto_mode: false,
      },
      cwd: '/work/scout',
      credentialsPath: '/data/c.json',
      binaryPath: null,
    });
    expect(template.start.input.model).toEqual({
      id: 'anthropic/claude-sonnet-4-5',
      options: { variant: 'high' },
    });
  });

  it('gives an Antigravity agent its reasoning effort and terminal sandbox, for the agent and for a room of its own', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'antigravity',
      definition: {
        ...definition,
        model: 'gemini-4-neon',
        advanced_config: { effort: 'high', sandbox: 'true' },
        room_settings: { 'room-1': { advanced_config: { effort: 'low' } } },
      },
      cwd: '/work/scout',
      credentialsPath: '/data/c.json',
      binaryPath: '/usr/bin/agy',
    });
    expect(template.start.input.model).toEqual({
      id: 'gemini-4-neon',
      options: { effort: 'high' },
    });
    expect(template.start.input.settings).toEqual({ effort: 'high', sandbox: 'true' });
    expect(template.rooms?.['room-1']?.settings).toEqual({ effort: 'low', sandbox: 'true' });
  });

  it('carries no settings for an agent whose provider’s adapter applies none', () => {
    const template = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'codex',
      definition: { ...definition, advanced_config: { effort: 'high' } },
      cwd: '/work/scout',
      credentialsPath: '/data/c.json',
      binaryPath: null,
    });
    expect(template.start.input).not.toHaveProperty('settings');
  });

  it('advertises the adapter’s own approval and question capabilities', () => {
    const codex = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'codex',
      definition,
      cwd: '/w',
      credentialsPath: '/c',
      binaryPath: null,
    });
    const claude = buildWatcherTemplate({
      agentId: 'agent-1',
      provider: 'claude',
      definition,
      cwd: '/w',
      credentialsPath: '/c',
      binaryPath: null,
    });
    expect(codex.session.capabilities).toMatchObject({ approvals: true, questions: false });
    expect(claude.session.capabilities).toMatchObject({ approvals: true, questions: true });
  });
});

describe('advancedConfigDefinitionProblem', () => {
  it('accepts the advanced configuration a provider applies', () => {
    expect(
      advancedConfigDefinitionProblem('opencode', {
        ...definition,
        advanced_config: { variant: 'high', maxSteps: 40, webSearch: 'false' },
      })
    ).toBeNull();
    expect(
      advancedConfigDefinitionProblem('antigravity', {
        ...definition,
        advanced_config: { effort: 'high', sandbox: 'false' },
      })
    ).toBeNull();
  });

  it('names a field this controller does not know for the provider', () => {
    expect(
      advancedConfigDefinitionProblem('codex', {
        ...definition,
        advanced_config: { sandbox: 'workspace-write' },
      })
    ).toMatch(/'sandbox'/);
    expect(
      advancedConfigDefinitionProblem('cursor', {
        ...definition,
        advanced_config: { effort: 'high' },
      })
    ).toMatch(/'effort'/);
  });

  it('takes the box model login an agent picks, which no session applies', () => {
    expect(
      advancedConfigDefinitionProblem('goose', {
        ...definition,
        advanced_config: { modelLogin: 'groq' },
      })
    ).toBeNull();
    expect(
      advancedConfigDefinitionProblem('claude', {
        ...definition,
        advanced_config: { modelLogin: 'amazon-bedrock' },
      })
    ).toBeNull();
    expect(modelLoginOf({ advanced_config: { modelLogin: 'groq' } })).toBe('groq');
    expect(modelLoginOf({ advanced_config: {} })).toBeUndefined();
  });

  it('accepts an empty configuration for a provider that applies no settings', () => {
    expect(
      advancedConfigDefinitionProblem('cursor', { ...definition, advanced_config: {} })
    ).toBeNull();
  });

  it('names a value of a shape this controller cannot apply', () => {
    expect(
      advancedConfigDefinitionProblem('opencode', {
        ...definition,
        advanced_config: { temperature: 'warm' },
      })
    ).toMatch(/'temperature'.*number/);
  });

  it('names a Claude Code setting its session cannot start with', () => {
    expect(
      advancedConfigDefinitionProblem('claude', {
        ...definition,
        advanced_config: { maxTurns: 1.5 },
      })
    ).toMatch(/maxTurns/);
  });
});
