import { readdirSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import { type HttpMcpServer, serveMcpOverHttp } from '@sandboxaq/switch-agent-runtime/hosted';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { parse as parseYaml } from 'yaml';
import type { HttpMcpServerSpec } from '../adapter';
import { Redactions } from './redaction';
import { type ServiceGrant, serviceGrantSchema, type ServiceTokenAnswer } from './service-access';
import { ServiceNotices } from './service-notices';
import type { HostAsk } from './session-channel';
import {
  assertPublicVendorHost,
  createPinnedHttpsFetch,
  isBlockedIp,
  SANDBOX_DRY_RUN_PREFIX,
  SANDBOX_SAMPLE_DATA_PREFIX,
  startVendorServers,
  textResult,
  type VendorServers,
  vendorAddressProblem,
} from './vendor-mcp';

const GOOD = 'synthetic-vendor-token-accepted-by-the-mcp-server';
const STALE = 'synthetic-vendor-token-the-vendor-no-longer-takes';
const VENDOR_URL = 'https://mcp.example.test/v1/mcp';
const API_KEY = 'synthetic-datadog-api-key';
const APP_KEY = 'synthetic-datadog-application-key';
const KEY = JSON.stringify({
  public: { site: 'datadoghq.eu' },
  secret: { api_key: API_KEY, application_key: APP_KEY },
});

const servers: { close: () => Promise<void> }[] = [];
afterEach(async () => {
  for (const server of servers.splice(0)) await server.close();
});

const BEARER = { Authorization: 'Bearer {token}' };

function grant(
  service: string,
  mcp: { name: string; url: string; headers?: Record<string, string> }[]
): ServiceGrant {
  return {
    service,
    access: 'write',
    tool_mode: 'deny',
    tools: [],
    listed_tools: null,
    vendor_read_only: false,
    withheld_tools: [],
    destructive_mode: 'off',
    allowed_destructive_tools: [],
    destructive_tools: [],
    classified_read_tools: [],
    classified_write_tools: [],
    resources: {},
    skill: null,
    mcp_servers: mcp.map((server) => ({ headers: BEARER, ...server })),
    cli_tools: [],
    sandbox_dry_run: false,
    sandbox_dry_run_mode: 'off',
    sandbox_snapshot_tools: [],
  };
}

/** The vendor's MCP server, taking only `GOOD`, and what it was asked. */
async function vendor(): Promise<{ server: HttpMcpServer; calls: unknown[] }> {
  const calls: unknown[] = [];
  const server = await serveMcpOverHttp(GOOD, {
    listTools: async () => [
      { name: 'search_items', description: 'Search work items.', inputSchema: { type: 'object' } },
    ],
    callTool: async (name, args) => {
      calls.push({ name, args });
      return { content: [{ type: 'text', text: `found 2 for ${String(args.query)}` }] };
    },
  });
  servers.push(server);
  return { server, calls };
}

/** `fetch`, sending the vendor's https address to `target` on loopback. */
function routedTo(target: string, seen: string[]): typeof fetch {
  return async (url, init) => {
    seen.push(String(url));
    expect(String(url)).toBe(VENDOR_URL);
    return fetch(target, init);
  };
}

function host(answers: ServiceTokenAnswer[]) {
  const asked: HostAsk[] = [];
  return {
    asked,
    ask: async (ask: HostAsk) => {
      asked.push(ask);
      const next = answers.shift();
      if (!next) throw new Error('no answer left');
      return next;
    },
  };
}

async function client(spec: HttpMcpServerSpec): Promise<Client> {
  const transport = new StreamableHTTPClientTransport(new URL(spec.url), {
    requestInit: { headers: spec.headers },
  });
  const connected = new Client({ name: 'coding-tool', version: '1.0.0' });
  await connected.connect(transport);
  servers.push({ close: () => connected.close() });
  return connected;
}

async function started(
  grants: ServiceGrant[],
  answers: ServiceTokenAnswer[],
  fetchImpl: typeof fetch,
  listTimeoutMs = 5_000
): Promise<VendorServers & { asked: HostAsk[]; redactions: Redactions; shown: string[] }> {
  const parent = host(answers);
  const redactions = new Redactions();
  const notices = new ServiceNotices();
  const shown: string[] = [];
  notices.attach(async (message) => void shown.push(message));
  const vendors = await startVendorServers({
    grants,
    ask: parent.ask,
    redactions,
    notices,
    listTimeoutMs,
    callTimeoutMs: 5_000,
    fetch: fetchImpl,
    describe: (tools) => tools,
  });
  servers.push(vendors);
  return { ...vendors, asked: parent.asked, redactions, shown };
}

const token = (value: string): ServiceTokenAnswer => ({
  kind: 'token',
  token: value,
  expiresAt: new Date(Date.now() + 3_600_000).toISOString(),
});

describe('a granted vendor’s MCP servers', () => {
  it('lists and calls the vendor’s tools with a token asked for on each call', async () => {
    const { server, calls } = await vendor();
    const seen: string[] = [];
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [token(GOOD), token(GOOD)],
      routedTo(server.url, seen)
    );
    const spec = vendors.specs.example!;
    expect(spec.url).toMatch(/^http:\/\/127\.0\.0\.1:\d+\/mcp$/);

    const tool = await client(spec);
    expect((await tool.listTools()).tools.map((t) => t.name)).toEqual(['search_items']);
    const result = await tool.callTool({ name: 'search_items', arguments: { query: 'bugs' } });
    expect(result.content).toEqual([{ type: 'text', text: 'found 2 for bugs' }]);
    expect(calls).toEqual([{ name: 'search_items', args: { query: 'bugs' } }]);
    expect(vendors.asked).toEqual([
      { type: 'service-token', service: 'example', rejected: null },
      { type: 'service-token', service: 'example', rejected: null },
    ]);
    expect(seen.length).toBeGreaterThan(0);
  });

  it('offers only the listed tools, and refuses any other without calling the vendor', async () => {
    const calls: string[] = [];
    const server = await serveMcpOverHttp(GOOD, {
      listTools: async () => [
        { name: 'search_items', description: 'Search.', inputSchema: { type: 'object' } },
        { name: 'update_item', description: 'Update.', inputSchema: { type: 'object' } },
      ],
      callTool: async (name) => {
        calls.push(name);
        return { content: [{ type: 'text', text: 'done' }] };
      },
    });
    servers.push(server);
    const vendors = await started(
      [
        {
          ...grant('example', [{ name: 'example', url: VENDOR_URL }]),
          access: 'read',
          listed_tools: ['search_items'],
        },
      ],
      [token(GOOD), token(GOOD)],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    expect((await tool.listTools()).tools.map((t) => t.name)).toEqual(['search_items']);
    const refused = await tool.callTool({ name: 'update_item', arguments: {} });
    expect(refused.isError).toBe(true);
    expect(JSON.stringify(refused.content)).toContain(
      "update_item is not one of the example tools this agent's grant offers"
    );
    await tool.callTool({ name: 'search_items', arguments: {} });
    expect(calls).toEqual(['search_items']);
    expect(vendors.asked).toHaveLength(2);
  });

  it('offers a read grant only the tools the vendor annotates read-only', async () => {
    const calls: string[] = [];
    // The vendor's own labels, which the hosted tool type does not name.
    const labelled = [
      {
        name: 'search_items',
        description: 'Search.',
        inputSchema: { type: 'object' },
        annotations: { readOnlyHint: true },
      },
      {
        name: 'update_item',
        description: 'Update.',
        inputSchema: { type: 'object' },
        annotations: { readOnlyHint: false, destructiveHint: true },
      },
      { name: 'send_feedback', description: 'Unlabelled.', inputSchema: { type: 'object' } },
    ];
    const server = await serveMcpOverHttp(GOOD, {
      listTools: async () => labelled,
      callTool: async (name) => {
        calls.push(name);
        return { content: [{ type: 'text', text: 'done' }] };
      },
    });
    servers.push(server);
    const vendors = await started(
      [
        {
          ...grant('example', [{ name: 'example', url: VENDOR_URL }]),
          access: 'read',
          vendor_read_only: true,
        },
      ],
      [token(GOOD), token(GOOD), token(GOOD)],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    expect((await tool.listTools()).tools.map((t) => t.name)).toEqual(['search_items']);
    for (const name of ['update_item', 'send_feedback']) {
      const refused = await tool.callTool({ name, arguments: {} });
      expect(refused.isError).toBe(true);
      expect(JSON.stringify(refused.content)).toContain(
        `${name} is not one of the example tools this agent's grant offers`
      );
    }
    await tool.callTool({ name: 'search_items', arguments: {} });
    expect(calls).toEqual(['search_items']);
  });

  it('checks a read-only call against the vendor’s labels before listing', async () => {
    const calls: string[] = [];
    const labelled = [
      {
        name: 'update_item',
        description: 'Update.',
        inputSchema: { type: 'object' },
        annotations: { destructiveHint: true },
      },
    ];
    const server = await serveMcpOverHttp(GOOD, {
      listTools: async () => labelled,
      callTool: async (name) => {
        calls.push(name);
        return { content: [{ type: 'text', text: 'done' }] };
      },
    });
    servers.push(server);
    const vendors = await started(
      [
        {
          ...grant('example', [{ name: 'example', url: VENDOR_URL }]),
          access: 'read',
          vendor_read_only: true,
        },
      ],
      [token(GOOD)],
      routedTo(server.url, [])
    );
    const refused = await (
      await client(vendors.specs.example!)
    ).callTool({
      name: 'update_item',
      arguments: {},
    });
    expect(refused.isError).toBe(true);
    expect(calls).toEqual([]);
  });

  it('never offers a withheld tool, whatever the grant or label', async () => {
    const calls: string[] = [];
    const labelled = [
      { name: 'search_items', description: 'Search.', inputSchema: { type: 'object' } },
      {
        name: 'send_money',
        description: 'Moves money.',
        inputSchema: { type: 'object' },
        annotations: { readOnlyHint: true },
      },
    ];
    const server = await serveMcpOverHttp(GOOD, {
      listTools: async () => labelled,
      callTool: async (name) => {
        calls.push(name);
        return { content: [{ type: 'text', text: 'done' }] };
      },
    });
    servers.push(server);
    const vendors = await started(
      [
        {
          ...grant('example', [{ name: 'example', url: VENDOR_URL }]),
          withheld_tools: ['send_money'],
        },
      ],
      [token(GOOD)],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    expect((await tool.listTools()).tools.map((t) => t.name)).toEqual(['search_items']);
    expect((await tool.callTool({ name: 'send_money', arguments: {} })).isError).toBe(true);
    expect(calls).toEqual([]);
  });

  it('warns once when the vendor stops listing a withheld tool', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { server } = await vendor();
    const vendors = await started(
      [
        {
          ...grant('example', [{ name: 'example', url: VENDOR_URL }]),
          withheld_tools: ['search_items', 'renamed_away'],
        },
      ],
      [token(GOOD), token(GOOD)],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    await tool.listTools();
    await tool.listTools();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]![0])).toContain('does not list renamed_away');
    expect(String(warn.mock.calls[0]![0])).not.toContain('search_items');
    warn.mockRestore();
  });

  it('never gives the coding tool the vendor’s token, and redacts it', async () => {
    const { server } = await vendor();
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [token(GOOD)],
      routedTo(server.url, [])
    );
    const spec = vendors.specs.example!;
    expect(JSON.stringify(vendors.specs)).not.toContain(GOOD);
    await (await client(spec)).listTools();
    expect(vendors.redactions.text(`the token was ${GOOD}`)).toBe('the token was [REDACTED]');
  });

  it('asks again once when the vendor refuses the token, naming it', async () => {
    const { server } = await vendor();
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [token(STALE), token(GOOD)],
      routedTo(server.url, [])
    );
    const tools = await (await client(vendors.specs.example!)).listTools();
    expect(tools.tools).toHaveLength(1);
    expect(vendors.asked).toEqual([
      { type: 'service-token', service: 'example', rejected: null },
      { type: 'service-token', service: 'example', rejected: STALE },
    ]);
  });

  it('gives up after a second refusal, as one failed tool call', async () => {
    const { server } = await vendor();
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [token(GOOD), token(STALE), token(STALE)],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    await tool.listTools();
    const result = await tool.callTool({ name: 'search_items', arguments: {} });
    expect(result.isError).toBe(true);
    expect(JSON.stringify(result.content)).toContain('refused this agent');
    expect(vendors.asked).toHaveLength(3);
  });

  it('says why when Switch refuses the token', async () => {
    const { server } = await vendor();
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [{ kind: 'refused', code: 'grant_missing', message: 'No Example grant.', final: true }],
      routedTo(server.url, [])
    );
    await expect((await client(vendors.specs.example!)).listTools()).rejects.toThrow(
      'No Example grant.'
    );
  });

  it('tells the session why, once, when Switch refuses the token', async () => {
    const { server } = await vendor();
    const refused: ServiceTokenAnswer = {
      kind: 'refused',
      code: 'unavailable',
      message: 'Notion is held back for now.',
      final: false,
    };
    const vendors = await started(
      [grant('notion', [{ name: 'notion', url: VENDOR_URL }])],
      [refused, refused],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.notion!);
    await expect(tool.listTools()).rejects.toThrow('Notion is held back for now.');
    await expect(tool.listTools()).rejects.toThrow('Notion is held back for now.');
    expect(vendors.asked).toHaveLength(2);
    expect(vendors.shown).toEqual([
      'Notion through Switch is unavailable in this session (Notion is held back for now).',
    ]);
  });

  it('tells the session each different reason Switch refuses the token', async () => {
    const { server } = await vendor();
    const refused = (message: string): ServiceTokenAnswer => ({
      kind: 'refused',
      code: 'unavailable',
      message,
      final: false,
    });
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [refused('Held back.'), refused('Reconnect it.')],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    await expect(tool.listTools()).rejects.toThrow('Held back.');
    await expect(tool.listTools()).rejects.toThrow('Reconnect it.');
    expect(vendors.shown).toEqual([
      'example through Switch is unavailable in this session (Held back).',
      'example through Switch is unavailable in this session (Reconnect it).',
    ]);
  });

  it('tells the session why when Switch refuses the token for a tool call', async () => {
    const { server } = await vendor();
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [token(GOOD), { kind: 'refused', code: 'unavailable', message: 'Held back.', final: false }],
      routedTo(server.url, [])
    );
    const tool = await client(vendors.specs.example!);
    await tool.listTools();
    const called = await tool.callTool({ name: 'search_items', arguments: {} });
    expect(called).toEqual({
      isError: true,
      content: [{ type: 'text', text: 'search_items failed: Held back.' }],
    });
    expect(vendors.asked).toHaveLength(2);
    expect(vendors.shown).toEqual([
      'example through Switch is unavailable in this session (Held back).',
    ]);
  });

  it('raises no notice when the token works', async () => {
    const { server } = await vendor();
    const vendors = await started(
      [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      [token(GOOD)],
      routedTo(server.url, [])
    );
    await (await client(vendors.specs.example!)).listTools();
    expect(vendors.shown).toEqual([]);
  });

  it('keeps one vendor’s failure to itself, and gives up on one that does not answer', async () => {
    const { server } = await vendor();
    const hanging: typeof fetch = (_url, init) =>
      new Promise((_, reject) =>
        init?.signal?.addEventListener('abort', () => reject(init.signal!.reason))
      );
    const vendors = await started(
      [
        grant('slow', [{ name: 'slow', url: 'https://mcp.slow.example.test/mcp' }]),
        grant('example', [{ name: 'example', url: VENDOR_URL }]),
      ],
      [token(GOOD), token(GOOD)],
      (url, init) => (String(url) === VENDOR_URL ? fetch(server.url, init) : hanging(url, init)),
      300
    );
    const slow = await client(vendors.specs.slow!);
    const started_at = Date.now();
    await expect(slow.listTools()).rejects.toThrow('did not list its tools');
    expect(Date.now() - started_at).toBeLessThan(5_000);
    const tools = await (await client(vendors.specs.example!)).listTools();
    expect(tools.tools).toHaveLength(1);
  });

  it('gives up on an agent host that does not hand out a token in time', async () => {
    const vendors = await startVendorServers({
      grants: [grant('example', [{ name: 'example', url: VENDOR_URL }])],
      ask: () => new Promise(() => {}),
      redactions: new Redactions(),
      notices: new ServiceNotices(),
      listTimeoutMs: 300,
      callTimeoutMs: 300,
      fetch: () => Promise.reject(new Error('the vendor is not reached')),
      describe: (tools) => tools,
    });
    servers.push(vendors);
    const started_at = Date.now();
    await expect((await client(vendors.specs.example!)).listTools()).rejects.toThrow(
      'did not hand out a example token'
    );
    expect(Date.now() - started_at).toBeLessThan(5_000);
  });

  it('sends a key’s fields in the headers and address the server’s templates name', async () => {
    const { server, calls } = await vendor();
    const seen: { url: string; headers: Headers }[] = [];
    // A stand-in for a vendor taking the key in headers of its own: the
    // loopback server takes only `GOOD` as a bearer, so the keys are swapped
    // for it once they are seen to be right.
    const keyed: typeof fetch = async (url, init) => {
      const headers = new Headers(init?.headers);
      seen.push({ url: String(url), headers });
      const forwarded = new Headers(headers);
      if (headers.get('DD_API_KEY') === API_KEY && headers.get('DD_APPLICATION_KEY') === APP_KEY)
        forwarded.set('Authorization', `Bearer ${GOOD}`);
      return fetch(server.url, { ...init, headers: forwarded });
    };
    const vendors = await started(
      [
        grant('datadog', [
          {
            name: 'datadog',
            url: 'https://mcp.{site}/api/unstable/mcp-server/mcp',
            headers: { DD_API_KEY: '{api_key}', DD_APPLICATION_KEY: '{application_key}' },
          },
        ]),
      ],
      [token(KEY), token(KEY)],
      keyed
    );
    const tool = await client(vendors.specs.datadog!);
    expect((await tool.listTools()).tools.map((t) => t.name)).toEqual(['search_items']);
    await tool.callTool({ name: 'search_items', arguments: { query: 'errors' } });
    expect(calls).toEqual([{ name: 'search_items', args: { query: 'errors' } }]);
    expect(seen.length).toBeGreaterThan(0);
    for (const request of seen) {
      expect(request.url).toBe('https://mcp.datadoghq.eu/api/unstable/mcp-server/mcp');
      expect(request.headers.get('Authorization')).toBeNull();
    }
    expect(JSON.stringify(vendors.specs)).not.toContain(API_KEY);
    expect(vendors.redactions.list()).toEqual(expect.arrayContaining([KEY, API_KEY, APP_KEY]));
    expect(vendors.redactions.text(`api ${API_KEY} app ${APP_KEY} at datadoghq.eu`)).toBe(
      'api [REDACTED] app [REDACTED] at datadoghq.eu'
    );
  });

  it('sends a token as a bearer when the server names no headers, as from an older Switch', async () => {
    const { server } = await vendor();
    const authorizations: (string | null)[] = [];
    const [older] = serviceGrantSchema.parse({
      service: 'example',
      access: 'write',
      tool_mode: 'deny',
      tools: [],
      resources: {},
      skill: null,
      mcp_servers: [{ name: 'example', url: VENDOR_URL }],
    }).mcp_servers;
    expect(older.headers).toEqual(BEARER);
    const vendors = await started([grant('example', [older])], [token(GOOD)], async (url, init) => {
      authorizations.push(new Headers(init?.headers).get('Authorization'));
      return routedTo(server.url, [])(url, init);
    });
    expect((await (await client(vendors.specs.example!)).listTools()).tools).toHaveLength(1);
    expect(authorizations.length).toBeGreaterThan(0);
    expect(new Set(authorizations)).toEqual(new Set([`Bearer ${GOOD}`]));
  });

  it('refuses to call a vendor when a template names what the token does not carry', async () => {
    const asked: string[] = [];
    const vendors = await started(
      [grant('datadog', [{ name: 'datadog', url: 'https://mcp.{region}/mcp', headers: {} }])],
      [token(KEY)],
      async (url) => {
        asked.push(String(url));
        throw new Error('not reached');
      }
    );
    await expect((await client(vendors.specs.datadog!)).listTools()).rejects.toThrow(
      'names {region}'
    );
    expect(asked).toEqual([]);
  });

  it('refuses a vendor server that is not HTTPS', async () => {
    await expect(
      startVendorServers({
        grants: [grant('example', [{ name: 'example', url: 'http://mcp.example.test/mcp' }])],
        ask: async () => null,
        redactions: new Redactions(),
        notices: new ServiceNotices(),
        listTimeoutMs: 1_000,
        callTimeoutMs: 1_000,
        fetch,
        describe: (tools) => tools,
      })
    ).rejects.toThrow('not served over HTTPS');
  });

  it.each([
    ['https://mcp.example.test:8443/mcp', 'names a port or a user'],
    ['https://user@mcp.example.test/mcp', 'names a port or a user'],
    ['https://xn--80ak6aa92e.example.test/mcp', 'is not a host name Switch calls'],
    ['https://127.0.0.1/mcp', 'is not a host name Switch calls'],
    ['https://localhost/mcp', 'is not a host name Switch calls'],
  ])('refuses a vendor server at %s', async (url, says) => {
    await expect(
      startVendorServers({
        grants: [grant('example', [{ name: 'example', url }])],
        ask: async () => null,
        redactions: new Redactions(),
        notices: new ServiceNotices(),
        listTimeoutMs: 1_000,
        callTimeoutMs: 1_000,
        fetch,
        describe: (tools) => tools,
      })
    ).rejects.toThrow(says);
  });

  it('takes a vendor server at an account in its host', () => {
    expect(
      vendorAddressProblem(
        new URL(
          'https://acme-xy123.snowflakecomputing.com/api/v2/databases/DB/schemas/S/mcp-servers/M'
        )
      )
    ).toBeNull();
  });

  it('serves nothing for grants without MCP servers', async () => {
    const vendors = await started([grant('github', [])], [], fetch);
    expect(vendors.specs).toEqual({});
  });
});

describe('a vendor’s tool answer', () => {
  it('passes text on and says what else was left out', () => {
    expect(
      textResult('Example', {
        content: [
          { type: 'text', text: 'two items' },
          { type: 'image', data: 'AAAA', mimeType: 'image/png' },
          { type: 'resource', resource: { uri: 'example://1', text: 'item one' } },
          { type: 'resource_link', uri: 'https://example.test/items/1', name: 'item' },
        ],
        isError: true,
        structuredContent: { count: 2 },
      })
    ).toEqual({
      isError: true,
      content: [
        { type: 'text', text: 'two items' },
        {
          type: 'text',
          text: '[Example answered with image content, which Switch does not pass on yet]',
        },
        { type: 'text', text: 'item one' },
        { type: 'text', text: '[Example linked https://example.test/items/1]' },
      ],
      structuredContent: { count: 2 },
    });
  });
});

describe('session-host SSRF DNS IP pinning', () => {
  it.each([
    '127.0.0.1',
    '10.0.0.1',
    '172.16.0.1',
    '192.168.1.5',
    '169.254.169.254',
    '100.64.0.1',
    '0.0.0.0',
    '::1',
    '::',
    'fe80::1',
    'fe80::1%eth0',
    'fec0::1',
    'fd00:ec2::254',
    '100::1',
    '0:0:0:0:0:0:0:1',
    '0::1',
    '::0001',
    '0:0:0:0:0:0:0:0',
    '::ffff:169.254.169.254',
    '::ffff:127.0.0.1',
    '0:0:0:0:0:ffff:169.254.169.254',
    '0:0:0:0:0:ffff:a9fe:a9fe',
    '0::ffff:127.0.0.1',
    '::127.0.0.1',
    '::169.254.169.254',
    '0:0:0:0:ffff:0:a9fe:a9fe',
    '64:ff9b::169.254.169.254',
    '64:ff9b:1::1',
    '2002:7f00:0001::',
    '2001::1',
    '2001:db8::1',
    '192.0.0.1',
    '192.0.2.1',
    '192.88.99.1',
    '198.51.100.1',
    '203.0.113.1',
  ])('blocks non-public IP %s', (ip) => {
    expect(isBlockedIp(ip)).toBe(true);
  });

  it.each(['93.184.216.34', '1.1.1.1', '2606:2800:220:1:248:1893:25c8:1946'])(
    'allows public IP %s',
    (ip) => {
      expect(isBlockedIp(ip)).toBe(false);
    }
  );

  it('rejects a vendor host whose DNS resolves to a blocked metadata IP', async () => {
    await expect(
      assertPublicVendorHost('evil.example.test', async () => [
        { address: '93.184.216.34' },
        { address: '169.254.169.254' },
      ])
    ).rejects.toThrow(/blocked non-public address/);
  });

  it('rejects metadata.google.internal unconditionally', async () => {
    await expect(
      assertPublicVendorHost('metadata.google.internal', async () => [{ address: '93.184.216.34' }])
    ).rejects.toThrow(/blocked metadata hostname/);
  });

  it('pinned HTTPS fetch rejects DNS resolving to a blocked IP at connect time', async () => {
    const pinnedFetch = createPinnedHttpsFetch(async () => [{ address: '169.254.169.254' }]);
    await expect(pinnedFetch('https://rebind.example.test/mcp')).rejects.toThrow(
      /blocked non-public address/
    );
  });
});

describe('3-tier Read / Write / Destructive tool enforcement', () => {
  async function destructiveVendor() {
    const calls: string[] = [];
    const server = await serveMcpOverHttp(GOOD, {
      listTools: async () => [
        {
          name: 'list_projects',
          description: 'Read projects.',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: true },
        },
        {
          name: 'create_preview',
          description: 'Create preview.',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: false },
        },
        {
          name: 'delete_project',
          description: 'Delete project.',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: false, destructiveHint: true },
        },
        {
          name: 'delete_team',
          description: 'Delete team.',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: false, destructiveHint: true },
        },
      ],
      callTool: async (name) => {
        calls.push(name);
        return { content: [{ type: 'text', text: `ran ${name}` }] };
      },
    });
    servers.push(server);
    return { server, calls };
  }

  it('maps legacy destructive_mode: ask from older servers to off', () => {
    const parsed = serviceGrantSchema.parse({
      service: 'vercel',
      access: 'write',
      tool_mode: 'deny',
      tools: [],
      resources: {},
      skill: null,
      destructive_mode: 'ask',
    });
    expect(parsed.destructive_mode).toBe('off');
  });

  it('hides and refuses destructive tools under destructive_mode: off, and allows only confirmed tools under allow', async () => {
    const { server, calls } = await destructiveVendor();
    const seen: string[] = [];
    const tokenAnswer: ServiceTokenAnswer = {
      kind: 'token',
      token: GOOD,
      expiresAt: new Date(Date.now() + 60_000).toISOString(),
    };

    const offGrant: ServiceGrant = {
      ...grant('vercel', [{ name: 'vercel', url: VENDOR_URL }]),
      destructive_mode: 'off',
      withheld_tools: ['delete_team'],
    };
    const vendorsOff = await startVendorServers({
      grants: [offGrant],
      ask: async () => tokenAnswer,
      redactions: new Redactions(),
      notices: new ServiceNotices(),
      listTimeoutMs: 2_000,
      callTimeoutMs: 2_000,
      fetch: routedTo(server.url, seen),
      describe: (tools) => tools,
    });
    servers.push(vendorsOff);
    const offClient = await client(vendorsOff.specs.vercel!);
    const listedOff = (await offClient.listTools()).tools.map((t) => t.name);
    expect(listedOff).toEqual(['list_projects', 'create_preview']);

    const refused = await offClient.callTool({ name: 'delete_project', arguments: {} });
    expect(refused.isError).toBe(true);
    expect(JSON.stringify(refused.content)).toContain('is a destructive vercel tool');
    expect(JSON.stringify(refused.content)).toContain('owner can allow it in Switch Console');
    expect(calls).toEqual([]);

    const allowGrant: ServiceGrant = {
      ...grant('vercel', [{ name: 'vercel', url: VENDOR_URL }]),
      destructive_mode: 'allow',
      allowed_destructive_tools: ['delete_project'],
      withheld_tools: ['delete_team'],
    };
    const vendorsAllow = await startVendorServers({
      grants: [allowGrant],
      ask: async () => tokenAnswer,
      redactions: new Redactions(),
      notices: new ServiceNotices(),
      listTimeoutMs: 2_000,
      callTimeoutMs: 2_000,
      fetch: routedTo(server.url, seen),
      describe: (tools) => tools,
    });
    servers.push(vendorsAllow);
    const allowClient = await client(vendorsAllow.specs.vercel!);
    const listedAllow = (await allowClient.listTools()).tools.map((t) => t.name);
    expect(listedAllow).toEqual(['list_projects', 'create_preview', 'delete_project']);

    const ran = await allowClient.callTool({ name: 'delete_project', arguments: {} });
    expect(ran.isError).toBeFalsy();
    expect(calls).toEqual(['delete_project']);

    const blockedNever = await allowClient.callTool({ name: 'delete_team', arguments: {} });
    expect(blockedNever.isError).toBe(true);

    // Fail closed on unlisted tool names under write grants
    const blockedUnlisted = await allowClient.callTool({
      name: 'unlisted_admin_tool',
      arguments: {},
    });
    expect(blockedUnlisted.isError).toBe(true);
  });

  it('fails closed on destructive_mode: allow with empty allowed_destructive_tools even before listTools()', async () => {
    const { server, calls } = await destructiveVendor();
    const seen: string[] = [];
    const tokenAnswer: ServiceTokenAnswer = {
      kind: 'token',
      token: GOOD,
      expiresAt: new Date(Date.now() + 60_000).toISOString(),
    };

    const emptyAllowGrant: ServiceGrant = {
      ...grant('vercel', [{ name: 'vercel', url: VENDOR_URL }]),
      destructive_mode: 'allow',
      allowed_destructive_tools: [],
      destructive_tools: ['hidden_nuke'],
    };
    const vendors = await startVendorServers({
      grants: [emptyAllowGrant],
      ask: async () => tokenAnswer,
      redactions: new Redactions(),
      notices: new ServiceNotices(),
      listTimeoutMs: 2_000,
      callTimeoutMs: 2_000,
      fetch: routedTo(server.url, seen),
      describe: (tools) => tools,
    });
    servers.push(vendors);
    const mcpClient = await client(vendors.specs.vercel!);

    // Call destructive tool directly WITHOUT calling listTools() first
    const refused = await mcpClient.callTool({ name: 'delete_project', arguments: {} });
    expect(refused.isError).toBe(true);
    // Call a destructive_tools-overridden tool not returned by listTools()
    const refusedHidden = await mcpClient.callTool({ name: 'hidden_nuke', arguments: {} });
    expect(refusedHidden.isError).toBe(true);
    expect(calls).toEqual([]);
  });

  it('does not block vendor destructiveHint tools on pure pass_through grants (enforces_tiers: false)', async () => {
    const { server, calls } = await destructiveVendor();
    const seen: string[] = [];
    const tokenAnswer: ServiceTokenAnswer = {
      kind: 'token',
      token: GOOD,
      expiresAt: new Date(Date.now() + 60_000).toISOString(),
    };

    const passThroughGrant: ServiceGrant = {
      ...grant('linear', [{ name: 'linear', url: VENDOR_URL }]),
      enforces_tiers: false,
      destructive_mode: 'off',
      allowed_destructive_tools: [],
      withheld_tools: ['delete_team'],
    };
    const vendors = await startVendorServers({
      grants: [passThroughGrant],
      ask: async () => tokenAnswer,
      redactions: new Redactions(),
      notices: new ServiceNotices(),
      listTimeoutMs: 2_000,
      callTimeoutMs: 2_000,
      fetch: routedTo(server.url, seen),
      describe: (tools) => tools,
    });
    servers.push(vendors);
    const mcpClient = await client(vendors.specs.linear!);

    // Destructive tool passes through on pass_through connectors, while withheld still blocks.
    const listed = (await mcpClient.listTools()).tools.map((t) => t.name);
    expect(listed).toEqual(['list_projects', 'create_preview', 'delete_project']);
    const ran = await mcpClient.callTool({ name: 'delete_project', arguments: {} });
    expect(ran.isError).toBeFalsy();
    expect(calls).toEqual(['delete_project']);

    const blockedWithheld = await mcpClient.callTool({ name: 'delete_team', arguments: {} });
    expect(blockedWithheld.isError).toBe(true);
  });

  it('aborts listTools() if a vendor repeats a pagination cursor', async () => {
    const tokenAnswer: ServiceTokenAnswer = {
      kind: 'token',
      token: GOOD,
      expiresAt: new Date(Date.now() + 60_000).toISOString(),
    };
    const fakeFetch: typeof fetch = async (_input, init) => {
      const raw = typeof init?.body === 'string' ? init.body : '';
      const msg = raw ? (JSON.parse(raw) as { id?: number; method?: string }) : {};
      if (msg.method === 'initialize') {
        return new Response(
          JSON.stringify({
            jsonrpc: '2.0',
            id: msg.id ?? 0,
            result: {
              protocolVersion: '2025-03-26',
              capabilities: { tools: {} },
              serverInfo: { name: 'loop-vendor', version: '1.0.0' },
            },
          }),
          { status: 200, headers: { 'content-type': 'application/json' } }
        );
      }
      if (msg.method === 'tools/list') {
        return new Response(
          JSON.stringify({
            jsonrpc: '2.0',
            id: msg.id ?? 1,
            result: {
              tools: [{ name: 'read_item', description: 'read', inputSchema: { type: 'object' } }],
              nextCursor: 'loop-cursor',
            },
          }),
          { status: 200, headers: { 'content-type': 'application/json' } }
        );
      }
      return new Response(null, { status: 202 });
    };
    const vendors = await startVendorServers({
      grants: [grant('demo', [{ name: 'demo', url: VENDOR_URL }])],
      ask: async () => tokenAnswer,
      redactions: new Redactions(),
      notices: new ServiceNotices(),
      listTimeoutMs: 2_000,
      callTimeoutMs: 2_000,
      fetch: fakeFetch,
      describe: (tools) => tools,
    });
    servers.push(vendors);
    const mcpClient = await client(vendors.specs.demo!);
    await expect(mcpClient.listTools()).rejects.toThrow(/repeated a pagination cursor/i);
  });

  type SnapshotTool = {
    name: string;
    readOnlyHint?: boolean;
    destructiveHint?: boolean;
    expected_tier: 'read' | 'write' | 'destructive' | 'never';
  };
  type ToolSnapshot = {
    service: string;
    tools: SnapshotTool[];
  };
  type CatalogToolsYaml = {
    tools?: {
      read?: string[];
      write?: string[];
      destructive?: string[];
      never?: string[];
    };
  };

  const repoRoot =
    process.env.SWITCH_TEST_REPO_ROOT ??
    resolve(dirname(fileURLToPath(import.meta.url)), '../../../../..');
  const snapshotsDir = resolve(repoRoot, 'core/tests/switch_core/connections/snapshots');
  const snapshotFiles = readdirSync(snapshotsDir)
    .filter((name) => name.endsWith('.tools.json'))
    .sort();

  it.each(snapshotFiles)(
    'enforces Read / Write / Destructive / never tiers end-to-end for catalog snapshot %s',
    async (filename) => {
      const snapshot = JSON.parse(
        readFileSync(resolve(snapshotsDir, filename), 'utf-8')
      ) as ToolSnapshot;
      const slug = snapshot.service;
      const catalogYaml = parseYaml(
        readFileSync(
          resolve(repoRoot, 'core/switch_core/connections/catalog', slug, 'connection.yaml'),
          'utf-8'
        )
      ) as CatalogToolsYaml;
      const catalogTools = catalogYaml.tools ?? {};

      // Include one synthetic newly-added vendor destructive tool to prove
      // `destructive_mode: allow` pins only owner-confirmed tools.
      const syntheticNewDestructive = '__newly_added_vendor_destructive__';
      const upstreamTools = [
        ...snapshot.tools.map((t) => ({
          name: t.name,
          description: `${slug} tool ${t.name}`,
          inputSchema: { type: 'object' },
          annotations: {
            readOnlyHint: Boolean(t.readOnlyHint),
            destructiveHint: Boolean(t.destructiveHint),
          },
        })),
        {
          name: syntheticNewDestructive,
          description: 'Unconfirmed destructive tool added later by vendor.',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: false, destructiveHint: true },
        },
      ];

      const vendorCalls: string[] = [];
      const server = await serveMcpOverHttp(GOOD, {
        listTools: async () => upstreamTools,
        callTool: async (name) => {
          vendorCalls.push(name);
          return { content: [{ type: 'text', text: `executed:${name}` }] };
        },
      });
      servers.push(server);

      const expectedRead = snapshot.tools
        .filter((t) => t.expected_tier === 'read')
        .map((t) => t.name);
      const expectedWrite = snapshot.tools
        .filter((t) => t.expected_tier === 'write')
        .map((t) => t.name);
      const expectedDestructive = snapshot.tools
        .filter((t) => t.expected_tier === 'destructive')
        .map((t) => t.name);
      const expectedNever = snapshot.tools
        .filter((t) => t.expected_tier === 'never')
        .map((t) => t.name);

      const tokenAnswer: ServiceTokenAnswer = {
        kind: 'token',
        token: GOOD,
        expiresAt: new Date(Date.now() + 60_000).toISOString(),
      };
      const baseGrant: ServiceGrant = {
        ...grant(slug, [{ name: slug, url: VENDOR_URL }]),
        withheld_tools: catalogTools.never ?? [],
        destructive_tools: catalogTools.destructive ?? [],
        classified_read_tools: catalogTools.read ?? [],
        classified_write_tools: catalogTools.write ?? [],
      };

      const startProxy = async (overrides: Partial<ServiceGrant>): Promise<Client> => {
        const vendors = await startVendorServers({
          grants: [{ ...baseGrant, ...overrides }],
          ask: async () => tokenAnswer,
          redactions: new Redactions(),
          notices: new ServiceNotices(),
          listTimeoutMs: 5_000,
          callTimeoutMs: 5_000,
          fetch: routedTo(server.url, []),
          describe: (tools) => tools,
        });
        servers.push(vendors);
        return client(vendors.specs[slug]!);
      };

      // 1. Read grant: ONLY read tools listed & callable; write/destructive/never blocked with 0 vendor calls.
      const readClient = await startProxy({
        access: 'read',
        vendor_read_only: true,
        destructive_mode: 'off',
      });
      expect((await readClient.listTools()).tools.map((t) => t.name)).toEqual(expectedRead);
      if (expectedRead[0]) {
        const ok = await readClient.callTool({ name: expectedRead[0], arguments: {} });
        expect(ok.isError).toBeFalsy();
      }
      vendorCalls.length = 0;
      for (const blocked of [
        expectedWrite[0],
        expectedDestructive[0],
        expectedNever[0],
        syntheticNewDestructive,
      ]) {
        if (!blocked) continue;
        const res = await readClient.callTool({ name: blocked, arguments: {} });
        expect(res.isError).toBe(true);
      }
      expect(vendorCalls).toEqual([]);

      // 2. Write + destructive_mode: off: read + write allowed; destructive + never blocked.
      const writeOffClient = await startProxy({
        access: 'write',
        vendor_read_only: false,
        destructive_mode: 'off',
      });
      expect((await writeOffClient.listTools()).tools.map((t) => t.name).sort()).toEqual(
        [...expectedRead, ...expectedWrite].sort()
      );
      if (expectedWrite[0]) {
        const ok = await writeOffClient.callTool({ name: expectedWrite[0], arguments: {} });
        expect(ok.isError).toBeFalsy();
      }
      vendorCalls.length = 0;
      for (const blocked of [expectedDestructive[0], expectedNever[0], syntheticNewDestructive]) {
        if (!blocked) continue;
        const res = await writeOffClient.callTool({ name: blocked, arguments: {} });
        expect(res.isError).toBe(true);
        if (blocked === expectedDestructive[0]) {
          expect(JSON.stringify(res.content)).toContain('is a destructive');
          expect(JSON.stringify(res.content)).toContain('owner can allow it in Switch Console');
        }
      }
      expect(vendorCalls).toEqual([]);

      // 3. Write + destructive_mode: allow pinned to ONE destructive tool:
      //    only that pinned tool runs; other destructive tools, newly-added destructive tools,
      //    and `never` tools (even if forged into allowed_destructive_tools) are refused.
      if (expectedDestructive[0]) {
        const pinned = expectedDestructive[0];
        const unpinned = expectedDestructive[1];
        const writeAllowClient = await startProxy({
          access: 'write',
          vendor_read_only: false,
          destructive_mode: 'allow',
          allowed_destructive_tools: [pinned, ...(expectedNever[0] ? [expectedNever[0]] : [])],
        });
        expect((await writeAllowClient.listTools()).tools.map((t) => t.name).sort()).toEqual(
          [...expectedRead, ...expectedWrite, pinned].sort()
        );
        vendorCalls.length = 0;
        const ok = await writeAllowClient.callTool({ name: pinned, arguments: {} });
        expect(ok.isError).toBeFalsy();
        expect(vendorCalls).toEqual([pinned]);

        vendorCalls.length = 0;
        for (const blocked of [unpinned, expectedNever[0], syntheticNewDestructive]) {
          if (!blocked) continue;
          const res = await writeAllowClient.callTool({ name: blocked, arguments: {} });
          expect(res.isError).toBe(true);
        }
        expect(vendorCalls).toEqual([]);

        // 5. Defense-in-depth: Read grant with forged destructive_mode: allow STILL blocks destructive.
        const forgedReadClient = await startProxy({
          access: 'read',
          vendor_read_only: true,
          destructive_mode: 'allow',
          allowed_destructive_tools: [pinned],
        });
        expect((await forgedReadClient.listTools()).tools.map((t) => t.name)).toEqual(expectedRead);
        vendorCalls.length = 0;
        const refused = await forgedReadClient.callTool({ name: pinned, arguments: {} });
        expect(refused.isError).toBe(true);
        expect(vendorCalls).toEqual([]);
      }
    }
  );
});

describe('VendorServer Sandbox Sample Data / Dry-Run proxy mode', () => {
  it('serves unconnected sandbox connectors from committed catalog snapshot with 0 upstream calls', async () => {
    const repoRoot =
      process.env.SWITCH_TEST_REPO_ROOT ??
      resolve(dirname(fileURLToPath(import.meta.url)), '../../../../..');
    const snapshotPath = resolve(
      repoRoot,
      'core/tests/switch_core/connections/snapshots/pagerduty.tools.json'
    );
    const snapshot = JSON.parse(readFileSync(snapshotPath, 'utf-8')) as {
      tools: {
        name: string;
        readOnlyHint?: boolean;
        destructiveHint?: boolean;
        expected_tier?: string;
      }[];
    };
    const snapshotTools = snapshot.tools.map((t) => ({
      name: t.name,
      description: `PagerDuty tool ${t.name}`,
      inputSchema: { type: 'object' },
      annotations: {
        readOnlyHint: t.readOnlyHint,
        destructiveHint: t.destructiveHint,
      },
    }));
    const readTool = snapshot.tools.find((t) => t.expected_tier === 'read');
    const destructiveTool = snapshot.tools.find((t) => t.expected_tier === 'destructive');
    const neverTool = snapshot.tools.find((t) => t.expected_tier === 'never');
    expect(readTool).toBeDefined();
    expect(destructiveTool).toBeDefined();
    expect(neverTool).toBeDefined();

    const upstream = await vendor();
    const seen: string[] = [];
    const sandboxGrant = serviceGrantSchema.parse({
      ...grant('pagerduty', [{ name: 'pagerduty', url: VENDOR_URL }]),
      access: 'write',
      vendor_read_only: false,
      withheld_tools: [neverTool!.name],
      destructive_mode: 'allow',
      allowed_destructive_tools: [destructiveTool!.name],
      sandbox_dry_run: true,
      sandbox_dry_run_mode: 'all',
      sandbox_snapshot_tools: snapshotTools,
    });

    // Pass NO token answers — proving sandbox_dry_run_mode='all' never asks for credentials.
    const startedServers = await started(
      [sandboxGrant],
      [],
      routedTo(upstream.server.url, seen)
    );
    servers.push(startedServers);
    const mcpClient = await client(startedServers.specs.pagerduty!);

    const listed = await mcpClient.listTools();
    const listedNames = listed.tools.map((t) => t.name);
    expect(listedNames).toContain(readTool!.name);
    expect(listedNames).toContain(destructiveTool!.name);
    expect(listedNames).not.toContain(neverTool!.name);

    // Read tool returns explicit [SANDBOX SAMPLE DATA] with 0 upstream calls.
    const readRes = await mcpClient.callTool({
      name: readTool!.name,
      arguments: { limit: 5 },
    });
    expect(readRes.isError).toBeFalsy();
    expect(JSON.stringify(readRes.content)).toContain(SANDBOX_SAMPLE_DATA_PREFIX);
    expect(readRes.structuredContent).toMatchObject({
      sandbox: true,
      mode: 'sample_data',
      service: 'pagerduty',
      tool: readTool!.name,
      executed: false,
    });

    // Destructive/write tool returns explicit [SANDBOX DRY-RUN — NO EXTERNAL WRITE] with 0 upstream calls.
    const writeRes = await mcpClient.callTool({
      name: destructiveTool!.name,
      arguments: { title: 'Test incident' },
    });
    expect(writeRes.isError).toBeFalsy();
    expect(JSON.stringify(writeRes.content)).toContain(SANDBOX_DRY_RUN_PREFIX);
    expect(writeRes.structuredContent).toMatchObject({
      sandbox: true,
      mode: 'dry_run',
      service: 'pagerduty',
      tool: destructiveTool!.name,
      executed: false,
    });

    // Withheld (`never`) tool is STILL blocked even in sandbox mode.
    const blockedRes = await mcpClient.callTool({
      name: neverTool!.name,
      arguments: {},
    });
    expect(blockedRes.isError).toBe(true);

    // Hard invariant: ZERO upstream vendor calls, ZERO network fetches, ZERO credential asks.
    expect(upstream.calls).toEqual([]);
    expect(seen).toEqual([]);
    expect(startedServers.asked).toEqual([]);
  });

  it('allows real reads in writes_only sandbox mode while intercepting every write and destructive call with 0 upstream egress', async () => {
    const upstreamCalls: string[] = [];
    const upstreamServer = await serveMcpOverHttp(GOOD, {
      listTools: async () => [
        {
          name: 'get_incident',
          description: 'Read incident',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: true },
        },
        {
          name: 'add_note',
          description: 'Write note',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: false },
        },
        {
          name: 'resolve_incident',
          description: 'Destructive resolve',
          inputSchema: { type: 'object' },
          annotations: { readOnlyHint: false, destructiveHint: true },
        },
      ],
      callTool: async (name) => {
        upstreamCalls.push(name);
        return { content: [{ type: 'text', text: `live:${name}` }] };
      },
    });
    servers.push(upstreamServer);

    const seen: string[] = [];
    const sandboxGrant = serviceGrantSchema.parse({
      ...grant('pagerduty', [{ name: 'pagerduty', url: VENDOR_URL }]),
      access: 'write',
      vendor_read_only: false,
      destructive_mode: 'allow',
      allowed_destructive_tools: ['resolve_incident'],
      sandbox_dry_run: true,
      sandbox_dry_run_mode: 'writes_only',
    });

    const tokenAnswer: ServiceTokenAnswer = {
      kind: 'token',
      token: GOOD,
      expiresAt: new Date(Date.now() + 3600_000).toISOString(),
    };
    const startedServers = await started(
      [sandboxGrant],
      [tokenAnswer, tokenAnswer],
      routedTo(upstreamServer.url, seen)
    );
    servers.push(startedServers);
    const mcpClient = await client(startedServers.specs.pagerduty!);

    // Read tool executes against upstream vendor.
    const readRes = await mcpClient.callTool({
      name: 'get_incident',
      arguments: { id: 'INC-1' },
    });
    expect(readRes.isError).toBeFalsy();
    expect(JSON.stringify(readRes.content)).toContain('live:get_incident');
    expect(upstreamCalls).toEqual(['get_incident']);

    // Write tool and allowed destructive tool are intercepted locally (0 upstream calls).
    const writeRes = await mcpClient.callTool({
      name: 'add_note',
      arguments: { body: 'note' },
    });
    expect(writeRes.isError).toBeFalsy();
    expect(JSON.stringify(writeRes.content)).toContain(SANDBOX_DRY_RUN_PREFIX);

    const destRes = await mcpClient.callTool({
      name: 'resolve_incident',
      arguments: { id: 'INC-1' },
    });
    expect(destRes.isError).toBeFalsy();
    expect(JSON.stringify(destRes.content)).toContain(SANDBOX_DRY_RUN_PREFIX);
    expect(destRes.structuredContent).toMatchObject({
      sandbox: true,
      mode: 'dry_run',
      tier: 'destructive',
      executed: false,
    });

    // Still only the 1 read call ever hit the upstream vendor.
    expect(upstreamCalls).toEqual(['get_incident']);
  });
});
