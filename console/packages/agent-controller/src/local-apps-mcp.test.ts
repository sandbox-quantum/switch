import { mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { localAppMcpFromDiscovery, readLocalAppMcpServers } from './local-apps-mcp';

const spec = (url: string) => ({
  transport: 'http',
  url,
  headers: { Authorization: 'Bearer token' },
});

const discovery = {
  version: 1,
  generatedAt: '2026-12-18T00:00:00.000Z',
  default: {
    mcpServers: { switch_blender: spec('http://127.0.0.1:1/mcp') },
    connectorMcpServers: [],
  },
  agents: {
    'agent-1': {
      mcpServers: {
        switch_blender: spec('http://127.0.0.1:2/mcp'),
        switch_unreal_guarded: spec('http://127.0.0.1:3/mcp'),
      },
      connectorMcpServers: ['switch_unreal_guarded'],
    },
  },
};

describe('localAppMcpFromDiscovery', () => {
  it('uses the agent’s own entry without merging looser default servers, and falls back to default otherwise', () => {
    expect(localAppMcpFromDiscovery(discovery, 'agent-1')).toEqual({
      mcpServers: {
        switch_blender: spec('http://127.0.0.1:2/mcp'),
        switch_unreal_guarded: spec('http://127.0.0.1:3/mcp'),
      },
      connectorMcpServers: ['switch_unreal_guarded'],
    });
    // An agent whose stricter policy puts all Blender tools on guarded must NOT inherit default's switch_blender.
    const strictDiscovery = {
      ...discovery,
      agents: {
        'strict-agent': {
          mcpServers: { switch_blender_guarded: spec('http://127.0.0.1:4/mcp') },
          connectorMcpServers: ['switch_blender_guarded'],
        },
      },
    };
    expect(localAppMcpFromDiscovery(strictDiscovery, 'strict-agent')).toEqual({
      mcpServers: { switch_blender_guarded: spec('http://127.0.0.1:4/mcp') },
      connectorMcpServers: ['switch_blender_guarded'],
    });
    expect(localAppMcpFromDiscovery(discovery, 'agent-2')).toEqual({
      mcpServers: { switch_blender: spec('http://127.0.0.1:1/mcp') },
      connectorMcpServers: [],
    });
  });

  it('is undefined for a document it cannot read, so a session still starts', () => {
    expect(localAppMcpFromDiscovery(null, 'agent-1')).toBeUndefined();
    expect(localAppMcpFromDiscovery({ version: 2 }, 'agent-1')).toBeUndefined();
    expect(
      localAppMcpFromDiscovery(
        { version: 1, default: { mcpServers: { bad: { transport: 'stdio' } } }, agents: {} },
        'agent-1'
      )
    ).toBeUndefined();
    expect(
      localAppMcpFromDiscovery({ version: 1, default: { mcpServers: {} }, agents: {} }, 'agent-1')
    ).toEqual({ mcpServers: {}, connectorMcpServers: [] });
  });
});

describe('readLocalAppMcpServers', () => {
  it('reads the discovery file Console published', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'switch-local-apps-mcp-'));
    const path = join(dir, 'local-apps-mcp.json');
    await writeFile(path, JSON.stringify(discovery), 'utf8');
    expect(await readLocalAppMcpServers(path, 'agent-1')).toMatchObject({
      connectorMcpServers: ['switch_unreal_guarded'],
    });
  });

  it('is undefined when no file was published', async () => {
    expect(await readLocalAppMcpServers(undefined, 'agent-1')).toBeUndefined();
    expect(
      await readLocalAppMcpServers('/nonexistent/local-apps-mcp.json', 'agent-1')
    ).toBeUndefined();
  });
});
