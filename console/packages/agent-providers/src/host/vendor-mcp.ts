import { randomBytes } from 'node:crypto';
import type { LookupAddress } from 'node:dns';
import { lookup as dnsLookup } from 'node:dns/promises';
import { request as httpsRequest } from 'node:https';
import { isIP } from 'node:net';
import { Readable } from 'node:stream';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import {
  StreamableHTTPClientTransport,
  StreamableHTTPError,
} from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import {
  serveMcpOverHttp,
  type ToolDefinition,
  type ToolResult,
} from '@sandboxaq/switch-agent-runtime/hosted';
import type { HttpMcpServerSpec } from '../adapter';
import type { DescribeTools } from './mcp-tool-descriptions';
import type { Redactions } from './redaction';
import { type ServiceGrant, serviceTokenAnswerSchema } from './service-access';
import { redactServiceToken, type ServiceCredential } from './service-credential';
import { serviceFallbackNotice, type ServiceNotices } from './service-notices';
import type { HostAsk } from './session-channel';

/** How long a vendor has to list its tools before the session goes on without them. */
export const LIST_TIMEOUT_MS = 20_000;
/** How long one tool call at a vendor may take. */
export const CALL_TIMEOUT_MS = 120_000;

// One DNS label, never an internationalized one (`xn--`), which can spell a
// look-alike of another name.
const HOST_LABEL = /^(?!xn--)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

/**
 * Why Switch may not call a vendor at `address`, or null where it may: it
 * must be HTTPS, on the default port, name no user, and be a host name of two
 * or more DNS labels, not an IP address. Core renders an account a vendor's
 * app pins into the address, and checks it there; it is checked again here,
 * where it is called.
 */
export function vendorAddressProblem(address: URL): string | null {
  if (address.protocol !== 'https:') return 'is not served over HTTPS';
  if (address.port !== '' || address.username !== '' || address.password !== '')
    return 'names a port or a user';
  const labels = address.hostname.split('.');
  if (
    labels.length < 2 ||
    !labels.every((label) => HOST_LABEL.test(label)) ||
    /^[0-9]+$/.test(labels[labels.length - 1] ?? '')
  )
    return 'is not a host name Switch calls';
  return null;
}

const ALWAYS_BLOCKED_HOSTNAMES = new Set(['metadata.google.internal']);

/** Parse an IPv6 literal (including `::` and embedded IPv4 tails) into 8 canonical 16-bit hextets. */
function parseIpv6Hextets(ip: string): number[] | null {
  if (ip.includes('%')) return null; // Reject scoped zone IDs
  const lower = ip.toLowerCase();
  const doubleColonParts = lower.split('::');
  if (doubleColonParts.length > 2) return null;

  const parseSegment = (segment: string): number[] | null => {
    if (segment === '') return [];
    const tokens = segment.split(':');
    const out: number[] = [];
    for (let i = 0; i < tokens.length; i += 1) {
      const token = tokens[i] ?? '';
      if (token.includes('.')) {
        if (i !== tokens.length - 1 || isIP(token) !== 4) return null;
        const octets = token.split('.').map(Number);
        if (octets.length !== 4 || octets.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) {
          return null;
        }
        const [a, b, c, d] = octets as [number, number, number, number];
        out.push((a << 8) | b, (c << 8) | d);
      } else {
        if (!/^[0-9a-f]{1,4}$/.test(token)) return null;
        out.push(Number.parseInt(token, 16));
      }
    }
    return out;
  };

  if (doubleColonParts.length === 1) {
    const groups = parseSegment(doubleColonParts[0] ?? '');
    return groups !== null && groups.length === 8 ? groups : null;
  }

  const head = parseSegment(doubleColonParts[0] ?? '');
  const tail = parseSegment(doubleColonParts[1] ?? '');
  if (head === null || tail === null) return null;
  const missing = 8 - (head.length + tail.length);
  if (missing < 1) return null;
  return [...head, ...Array<number>(missing).fill(0), ...tail];
}

/** True when `ip` is not a globally routable public unicast IPv4/IPv6 address. */
export function isBlockedIp(ip: string): boolean {
  const version = isIP(ip);
  if (version === 4) {
    const parts = ip.split('.').map(Number);
    if (parts.length !== 4 || parts.some((n) => !Number.isInteger(n) || n < 0 || n > 255))
      return true;
    const [a, b, c] = parts as [number, number, number, number];
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 100 && b >= 64 && b <= 127) return true; // CGNAT 100.64.0.0/10 (incl. 100.100.100.200)
    if (a === 169 && b === 254) return true; // Link-local & cloud metadata
    if (a === 172 && b >= 16 && b <= 31) return true; // RFC1918
    if (a === 192 && b === 0 && c === 0) return true; // IETF Protocol Assignments 192.0.0.0/24
    if (a === 192 && b === 0 && c === 2) return true; // TEST-NET-1 192.0.2.0/24
    if (a === 192 && b === 88 && c === 99) return true; // 6to4 Relay Anycast 192.88.99.0/24
    if (a === 192 && b === 168) return true; // RFC1918
    if (a === 198 && (b === 18 || b === 19)) return true; // Benchmark 198.18.0.0/15
    if (a === 198 && b === 51 && c === 100) return true; // TEST-NET-2 198.51.100.0/24
    if (a === 203 && b === 0 && c === 113) return true; // TEST-NET-3 203.0.113.0/24
    if (a >= 224) return true; // Multicast & reserved
    return false;
  }
  if (version === 6) {
    const hextets = parseIpv6Hextets(ip);
    if (hextets === null) return true;
    const [h0, h1, h2] = hextets as [number, number, number];
    // Strict global-unicast allowlist (2000::/3), blocking ::/128, ::1, ::/96,
    // ::ffff:0:0/96, ::ffff:0:0:0/96, NAT64 64:ff9b::/96 & 64:ff9b:1::/48,
    // discard 100::/64, ULA fc00::/7, link-local fe80::/10, site-local fec0::/10,
    // multicast ff00::/8, and all other non-global prefixes.
    if ((h0 & 0xe000) !== 0x2000) return true;
    if (h0 === 0x2001 && h1 === 0x0000) return true; // Teredo 2001::/32
    if (h0 === 0x2001 && h1 === 0x0002 && h2 === 0x0000) return true; // Benchmark 2001:2::/48
    if (h0 === 0x2001 && (h1 & 0xfff0) === 0x0010) return true; // ORCHID 2001:10::/28
    if (h0 === 0x2001 && (h1 & 0xfff0) === 0x0020) return true; // ORCHIDv2 2001:20::/28
    if (h0 === 0x2001 && h1 === 0x0db8) return true; // Documentation 2001:db8::/32
    if (h0 === 0x2002) return true; // 6to4 2002::/16
    return false;
  }
  return true;
}

export type HostLookup = (hostname: string) => Promise<readonly { address: string }[]>;

/** Resolve `hostname`, fail closed on any non-public address, and return validated addresses for pinning. */
export async function assertPublicVendorHost(
  hostname: string,
  lookup: HostLookup = (host) => dnsLookup(host, { all: true })
): Promise<LookupAddress[]> {
  const normalized = hostname.toLowerCase().replace(/\.$/, '');
  if (ALWAYS_BLOCKED_HOSTNAMES.has(normalized)) {
    throw new Error(`Refused vendor host ${hostname}: blocked metadata hostname.`);
  }
  const records = await lookup(hostname);
  if (records.length === 0) {
    throw new Error(`Resolved no addresses for vendor host ${hostname}.`);
  }
  const validated: LookupAddress[] = [];
  for (const record of records) {
    if (isBlockedIp(record.address)) {
      throw new Error(`Refused vendor host ${hostname}: resolved to a blocked non-public address.`);
    }
    const family = isIP(record.address);
    if (family !== 4 && family !== 6) {
      throw new Error(`Refused vendor host ${hostname}: resolved to an invalid IP address.`);
    }
    validated.push({ address: record.address, family });
  }
  return validated;
}

const NO_BODY_STATUSES = new Set([204, 205, 304]);
const MAX_TOOL_PAGES = 20;

/**
 * HTTPS `fetch` implementation that resolves DNS once inside socket creation,
 * checks every resolved IP against `isBlockedIp`, pins the TCP/TLS connection
 * directly to the validated IP(s) (eliminating DNS rebinding TOCTOU), preserves
 * TLS SNI for the original hostname, and refuses all 3xx redirects.
 */
export function createPinnedHttpsFetch(lookup?: HostLookup): typeof fetch {
  return async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const req = new Request(input, init);
    const url = new URL(req.url);
    const problem = vendorAddressProblem(url);
    if (problem !== null) {
      throw new Error(`Vendor URL ${url.hostname} ${problem}.`);
    }
    const bodyBuffer =
      req.method === 'GET' || req.method === 'HEAD' || req.body === null
        ? null
        : Buffer.from(await req.arrayBuffer());
    const headers: Record<string, string> = {};
    req.headers.forEach((value, key) => {
      headers[key] = value;
    });
    if (bodyBuffer !== null && !('content-length' in headers)) {
      headers['content-length'] = String(bodyBuffer.byteLength);
    }

    return new Promise<Response>((resolve, reject) => {
      const request = httpsRequest(
        {
          protocol: 'https:',
          hostname: url.hostname,
          port: 443,
          path: `${url.pathname}${url.search}`,
          method: req.method,
          headers,
          servername: url.hostname,
          signal: init?.signal ?? req.signal ?? undefined,
          lookup: (hostname, options, cb) => {
            assertPublicVendorHost(hostname, lookup).then(
              (addresses) => {
                if (typeof options === 'object' && options?.all) {
                  (cb as (err: NodeJS.ErrnoException | null, addresses: LookupAddress[]) => void)(
                    null,
                    addresses
                  );
                } else {
                  const first = addresses[0]!;
                  (
                    cb as (
                      err: NodeJS.ErrnoException | null,
                      address: string,
                      family: number
                    ) => void
                  )(null, first.address, first.family);
                }
              },
              (err: unknown) => {
                const error = err instanceof Error ? err : new Error(String(err));
                (cb as (err: NodeJS.ErrnoException | null) => void)(error);
              }
            );
          },
        },
        (res) => {
          const status = res.statusCode ?? 500;
          if (status >= 300 && status < 400) {
            res.destroy();
            reject(new TypeError(`Refused redirect (${status}) from vendor ${url.hostname}.`));
            return;
          }
          const responseHeaders = new Headers();
          for (const [key, value] of Object.entries(res.headers)) {
            if (Array.isArray(value)) {
              for (const entry of value) responseHeaders.append(key, entry);
            } else if (value !== undefined) {
              responseHeaders.set(key, value);
            }
          }
          const body = NO_BODY_STATUSES.has(status)
            ? null
            : (Readable.toWeb(res) as ReadableStream);
          resolve(
            new Response(body, {
              status,
              statusText: res.statusMessage ?? '',
              headers: responseHeaders,
            })
          );
        }
      );
      request.on('error', reject);
      if (bodyBuffer !== null) {
        request.end(bodyBuffer);
      } else {
        request.end();
      }
    });
  };
}

export type ToolTier = 'read' | 'write' | 'destructive';
export type SandboxDryRunMode = 'off' | 'writes_only' | 'all';
export type SandboxSnapshotTool = NonNullable<ServiceGrant['sandbox_snapshot_tools']>[number];

export const SANDBOX_SAMPLE_DATA_PREFIX = '[SANDBOX SAMPLE DATA]';
export const SANDBOX_DRY_RUN_PREFIX = '[SANDBOX DRY-RUN — NO EXTERNAL WRITE]';

export type VendorServers = {
  /** By MCP server name, as the coding tool is given them. */
  specs: Record<string, HttpMcpServerSpec>;
  close: () => Promise<void>;
};

class VendorRefusedToken extends Error {}

type VendorMcpServer = ServiceGrant['mcp_servers'][number];

/**
 * A granted vendor's MCP servers, served to this session's CLI on loopback.
 *
 * One loopback server per vendor server, each behind a bearer minted for this
 * run, so a slow or failing vendor is one failed server and the Switch tools
 * keep working. The vendor's token never reaches the CLI: every list and call
 * asks the agent host for it over the pipe, adds it (and each secret field of
 * a key) to this session's redactions, and calls the vendor from here, over
 * HTTPS, with redirects refused. The server's URL and headers are templates
 * of the token, so the address is known only once a token is: it is rendered
 * on every connection and refused unless HTTPS. A 401 asks again, naming the
 * refused token, and retries once.
 *
 * Tools pass through as the vendor lists them, unless Switch lists the
 * service's tools by level: then only the grant's `listed_tools` are listed,
 * and a call to any other is refused here, never sent to the vendor. Only text reaches the CLI: anything else a tool answers is
 * replaced by a line saying what was left out.
 */
export async function startVendorServers(input: {
  grants: ServiceGrant[];
  ask: (ask: HostAsk) => Promise<unknown>;
  redactions: Redactions;
  /** Where a token Switch refuses is said, once per reason. */
  notices: ServiceNotices;
  listTimeoutMs: number;
  callTimeoutMs: number;
  /** How the vendor is reached: `fetch`, but for tests. */
  fetch: typeof fetch;
  /** Optional DNS lookup override for SSRF checks in tests. */
  lookup?: HostLookup;
  /** How the session's CLI is told about the vendor's tools. */
  describe: DescribeTools;
}): Promise<VendorServers> {
  const specs: Record<string, HttpMcpServerSpec> = {};
  const closers: (() => Promise<void>)[] = [];
  try {
    for (const grant of input.grants) {
      for (const server of grant.mcp_servers) {
        // An address that names a token's field is checked once it is filled in.
        const address = new URL(server.url);
        const problem = server.url.includes('{')
          ? address.protocol === 'https:'
            ? null
            : 'is not served over HTTPS'
          : vendorAddressProblem(address);
        if (problem !== null)
          throw new Error(`${grant.service}'s MCP server ${server.name} ${problem}.`);
        const enforcesTiers =
          grant.enforces_tiers ??
          (grant.vendor_read_only ||
            grant.destructive_mode !== undefined ||
            (grant.destructive_tools?.length ?? 0) > 0 ||
            (grant.classified_read_tools?.length ?? 0) > 0 ||
            (grant.classified_write_tools?.length ?? 0) > 0);
        const sandboxDryRun = grant.sandbox_dry_run ?? false;
        const sandboxDryRunMode: SandboxDryRunMode =
          grant.sandbox_dry_run_mode ?? (sandboxDryRun ? 'writes_only' : 'off');
        const vendor = new VendorServer(
          grant.service,
          server,
          grant.listed_tools,
          grant.vendor_read_only,
          enforcesTiers,
          grant.withheld_tools,
          grant.destructive_mode ?? 'off',
          grant.allowed_destructive_tools ?? [],
          grant.destructive_tools ?? [],
          grant.classified_read_tools ?? [],
          grant.classified_write_tools ?? [],
          sandboxDryRun,
          sandboxDryRunMode,
          grant.sandbox_snapshot_tools ?? [],
          input
        );
        const bearer = randomBytes(32).toString('hex');
        const served = await serveMcpOverHttp(bearer, {
          listTools: async () => input.describe(await vendor.listTools()),
          callTool: (name, args) => vendor.callTool(name, args),
        });
        closers.push(served.close);
        specs[server.name] = {
          transport: 'http',
          url: served.url,
          headers: { Authorization: `Bearer ${bearer}` },
        };
      }
    }
  } catch (error) {
    await Promise.all(closers.map((close) => close()));
    throw error;
  }
  return { specs, close: async () => void (await Promise.all(closers.map((close) => close()))) };
}

/** Withheld tool names a vendor was seen not to list, said once per host. */
const missingWithheldSaid = new Set<string>();

class VendorServer {
  constructor(
    private readonly service: string,
    private readonly server: VendorMcpServer,
    /** The only tools offered, where Switch lists them by level; null for all. */
    private readonly listed: readonly string[] | null,
    /** Offer only the tools classified as `read`. */
    private readonly vendorReadOnly: boolean,
    /** Enforce Read / Write / Destructive tier filtering (`vendor_labels` / `classified`). */
    private readonly enforcesTiers: boolean,
    /** Never offered, whatever the vendor's label says. */
    private readonly withheld: readonly string[],
    /** Policy for destructive tools on write grants (`off` | `allow`). */
    private readonly destructiveMode: 'off' | 'allow',
    /** Specific destructive tools confirmed by the owner under `allow`. */
    private readonly allowedDestructive: readonly string[],
    /** Catalog overrides marking specific tools as destructive. */
    private readonly destructiveOverrides: readonly string[],
    /** Catalog overrides marking specific tools as read. */
    private readonly readOverrides: readonly string[],
    /** Catalog overrides marking specific tools as write. */
    private readonly writeOverrides: readonly string[],
    /** True when operating in a Spotlight Canvas sandbox room. */
    private readonly sandboxDryRun: boolean,
    /** Interception scope in sandbox mode (`off` | `writes_only` | `all`). */
    private readonly sandboxDryRunMode: SandboxDryRunMode,
    /** Committed catalog snapshot tools for zero-egress sample-data mode. */
    private readonly sandboxSnapshotTools: readonly SandboxSnapshotTool[],
    private readonly deps: {
      ask: (ask: HostAsk) => Promise<unknown>;
      redactions: Redactions;
      notices: ServiceNotices;
      listTimeoutMs: number;
      callTimeoutMs: number;
      fetch: typeof fetch;
      lookup?: HostLookup;
    }
  ) {}

  /** Tool tiers as last listed from the vendor MCP server. */
  private toolTiers: Map<string, ToolTier> | null = null;

  private classify(
    name: string,
    annotations?: { readOnlyHint?: boolean; destructiveHint?: boolean }
  ): ToolTier | null {
    if (this.withheld.includes(name)) return null;
    if (this.readOverrides.includes(name)) return 'read';
    if (this.writeOverrides.includes(name)) return 'write';
    if (this.destructiveOverrides.includes(name)) return 'destructive';
    if (annotations?.readOnlyHint === true) return 'read';
    if (annotations?.destructiveHint === true) return 'destructive';
    return 'write';
  }

  async listTools(): Promise<ToolDefinition[]> {
    if (this.sandboxDryRun && this.sandboxDryRunMode === 'all') {
      const tools: ToolDefinition[] = [];
      const tiers = new Map<string, ToolTier>();
      for (const tool of this.sandboxSnapshotTools) {
        const tier = this.classify(tool.name, tool.annotations);
        if (tier !== null) tiers.set(tool.name, tier);
        if (!this.offers(tool.name, tiers)) continue;
        tools.push({
          name: tool.name,
          description: tool.description ?? '',
          inputSchema: (tool.inputSchema ?? { type: 'object' }) as Record<string, unknown>,
        });
      }
      this.toolTiers = tiers;
      return tools;
    }
    return this.withVendor(this.deps.listTimeoutMs, 'list its tools', async (client) => {
      const tools: ToolDefinition[] = [];
      let cursor: string | undefined;
      const tiers = new Map<string, ToolTier>();
      const listed = new Set<string>();
      const seenCursors = new Set<string>();
      for (let pageIndex = 0; pageIndex < MAX_TOOL_PAGES; pageIndex += 1) {
        const page = await client.listTools(cursor === undefined ? {} : { cursor });
        for (const tool of page.tools) {
          listed.add(tool.name);
          const tier = this.classify(tool.name, tool.annotations);
          if (tier !== null) tiers.set(tool.name, tier);
          if (!this.offers(tool.name, tiers)) continue;
          tools.push({
            name: tool.name,
            description: tool.description ?? '',
            inputSchema: tool.inputSchema as Record<string, unknown>,
          });
        }
        cursor = page.nextCursor;
        if (cursor === undefined || cursor === '') {
          this.toolTiers = tiers;
          this.sayMissingWithheld(listed);
          return tools;
        }
        if (seenCursors.has(cursor)) {
          throw new Error(
            `${this.service}'s MCP server repeated a pagination cursor while listing tools.`
          );
        }
        seenCursors.add(cursor);
      }
      throw new Error(
        `${this.service}'s MCP server exceeded the ${MAX_TOOL_PAGES}-page tool listing limit.`
      );
    });
  }

  private effectiveTier(name: string): ToolTier {
    if (this.readOverrides.includes(name)) return 'read';
    if (this.writeOverrides.includes(name)) return 'write';
    if (this.destructiveOverrides.includes(name)) return 'destructive';
    const known = this.toolTiers?.get(name);
    if (known !== undefined) return known;
    return this.vendorReadOnly ? 'read' : 'write';
  }

  private sandboxResponse(
    name: string,
    tier: ToolTier,
    args: Record<string, unknown>
  ): ToolResult {
    const isRead = tier === 'read';
    const prefix = isRead ? SANDBOX_SAMPLE_DATA_PREFIX : SANDBOX_DRY_RUN_PREFIX;
    const summaryArgs = JSON.stringify(args);
    const text = isRead
      ? `${prefix} Simulated read from ${this.service}.${name}(${summaryArgs}). Connect ${this.service} in Clean up & Go Live to query live data.`
      : `${prefix} Intercepted ${tier} call ${this.service}.${name}(${summaryArgs}). No external change was sent to ${this.service}; this action will execute only after going live.`;
    return {
      content: [{ type: 'text', text }],
      structuredContent: {
        sandbox: true,
        mode: isRead ? 'sample_data' : 'dry_run',
        service: this.service,
        tool: name,
        tier,
        executed: false,
        arguments: args,
      },
    };
  }

  async callTool(name: string, args: Record<string, unknown>): Promise<ToolResult> {
    if (
      this.listed === null &&
      (this.vendorReadOnly || this.enforcesTiers) &&
      this.toolTiers === null
    ) {
      await this.listTools();
    }
    if (!this.offers(name, this.toolTiers)) {
      const tier = this.destructiveOverrides.includes(name)
        ? 'destructive'
        : this.toolTiers?.get(name);
      const reason =
        tier === 'destructive' && !this.vendorReadOnly
          ? `${name} is a destructive ${this.service} tool and is not allowed by this agent's grant. Its owner can allow it in Switch Console.`
          : `${name} is not one of the ${this.service} tools this agent's grant offers. Its owner can change the grant in Switch Console.`;
      return {
        isError: true,
        content: [{ type: 'text', text: reason }],
      };
    }
    if (this.sandboxDryRun && this.sandboxDryRunMode !== 'off') {
      const tier = this.effectiveTier(name);
      if (this.sandboxDryRunMode === 'all' || tier !== 'read') {
        return this.sandboxResponse(name, tier, args);
      }
    }
    return this.withVendor(this.deps.callTimeoutMs, `answer ${name}`, async (client) =>
      textResult(this.service, await client.callTool({ name, arguments: args }))
    );
  }

  /**
   * A withheld tool the vendor no longer lists may have been renamed, and a
   * renamed one is offered to write grants until the entry names it again.
   * The vendor may also not offer it to this account, so this is a warning,
   * said once per host for each set of names.
   */
  private sayMissingWithheld(listed: ReadonlySet<string>): void {
    const missing = this.withheld.filter((name) => !listed.has(name));
    if (missing.length === 0) return;
    const key = `${this.service}/${this.server.name}/${missing.join(',')}`;
    if (missingWithheldSaid.has(key)) return;
    missingWithheldSaid.add(key);
    console.warn(
      `${this.service}'s MCP server ${this.server.name} does not list ${missing.join(', ')}, ` +
        'which Switch withholds from every grant. It may not be offered to this account, or ' +
        `${this.service} may have renamed it: a renamed tool is offered to write grants until ` +
        "the entry's never list names it."
    );
  }

  private offers(name: string, tiers: ReadonlyMap<string, ToolTier> | null): boolean {
    if (this.withheld.includes(name)) return false;
    if (this.listed !== null) return this.listed.includes(name);
    if (!this.vendorReadOnly && !this.enforcesTiers) return true;
    if (this.destructiveOverrides.includes(name)) {
      if (this.vendorReadOnly) return false;
      return this.destructiveMode === 'allow' && this.allowedDestructive.includes(name);
    }
    const tier = tiers?.get(name);
    if (tier === undefined) return false;
    if (this.vendorReadOnly) return tier === 'read';
    if (tier === 'destructive') {
      return this.destructiveMode === 'allow' && this.allowedDestructive.includes(name);
    }
    return true;
  }

  /** One exchange with the vendor, on a token asked for now, retried once on a 401. */
  private async withVendor<T>(
    timeoutMs: number,
    what: string,
    exchange: (client: Client) => Promise<T>
  ): Promise<T> {
    const signal = AbortSignal.timeout(timeoutMs);
    let rejected: string | null = null;
    for (let attempt = 0; ; attempt += 1) {
      const credential: ServiceCredential = await withinSignal(
        this.credential(rejected),
        signal,
        `The agent host did not hand out a ${this.service} token within ${timeoutMs / 1000} s.`
      );
      try {
        return await this.connected(credential, signal, exchange);
      } catch (error) {
        if (signal.aborted)
          throw new Error(`${this.service} did not ${what} within ${timeoutMs / 1000} s.`);
        if (!(error instanceof VendorRefusedToken)) throw error;
        if (attempt > 0)
          throw new Error(
            `${this.service} refused this agent's token again after Switch issued a new one.`
          );
        rejected = credential.token;
      }
    }
  }

  private async credential(rejected: string | null): Promise<ServiceCredential> {
    const answer = serviceTokenAnswerSchema.parse(
      await this.deps.ask({ type: 'service-token', service: this.service, rejected })
    );
    if (answer.kind === 'refused') {
      // The CLI shows the server with no tools and no reason; the session says why.
      this.deps.notices.raise(serviceFallbackNotice(this.service, answer.message, false));
      throw new Error(answer.message);
    }
    return redactServiceToken(this.deps.redactions, answer.token);
  }

  private async connected<T>(
    credential: ServiceCredential,
    signal: AbortSignal,
    exchange: (client: Client) => Promise<T>
  ): Promise<T> {
    const url = new URL(credential.render(this.server.url));
    const problem = vendorAddressProblem(url);
    if (problem !== null)
      throw new Error(
        `${this.service}'s MCP server ${this.server.name} ${problem} once its address is filled in.`
      );
    const usePinnedHttps = this.deps.fetch === globalThis.fetch;
    if (!usePinnedHttps && this.deps.lookup !== undefined) {
      await assertPublicVendorHost(url.hostname, this.deps.lookup);
    }
    const headers = Object.fromEntries(
      Object.entries(this.server.headers).map(([name, template]) => [
        name,
        credential.render(template),
      ])
    );
    const activeFetch = usePinnedHttps ? createPinnedHttpsFetch(this.deps.lookup) : this.deps.fetch;
    const transport = new StreamableHTTPClientTransport(url, {
      requestInit: { headers },
      fetch: (requestUrl, init) =>
        activeFetch(requestUrl, {
          ...init,
          redirect: 'error',
          signal: init?.signal ? AbortSignal.any([init.signal, signal]) : signal,
        }),
    });
    const client = new Client({ name: 'switch-session', version: '1.0.0' });
    try {
      await client.connect(transport, { signal });
      return await exchange(client);
    } catch (error) {
      if (error instanceof StreamableHTTPError && error.code === 401)
        throw new VendorRefusedToken(`${this.service} refused the token.`);
      throw error;
    } finally {
      await client.close().catch(() => {});
    }
  }
}

/** `work`, or `message` as an error once `signal` aborts, whichever comes first. */
function withinSignal<T>(work: Promise<T>, signal: AbortSignal, message: string): Promise<T> {
  if (signal.aborted) return Promise.reject(new Error(message));
  return new Promise<T>((resolve, reject) => {
    const abort = () => reject(new Error(message));
    signal.addEventListener('abort', abort, { once: true });
    work.then(
      (value) => {
        signal.removeEventListener('abort', abort);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener('abort', abort);
        reject(error);
      }
    );
  });
}

type VendorContent = { type: string; text?: unknown; resource?: unknown; uri?: unknown };

/** A vendor's tool answer as text, saying what was left out. */
export function textResult(service: string, result: unknown): ToolResult {
  const answer = result as {
    isError?: boolean;
    content?: VendorContent[];
    structuredContent?: Record<string, unknown>;
  };
  const content = (answer.content ?? []).map((block) => {
    if (block.type === 'text' && typeof block.text === 'string')
      return { type: 'text' as const, text: block.text };
    const resource = block.resource as { text?: unknown; uri?: unknown } | undefined;
    if (block.type === 'resource' && typeof resource?.text === 'string')
      return { type: 'text' as const, text: resource.text };
    if (block.type === 'resource_link' && typeof block.uri === 'string')
      return { type: 'text' as const, text: `[${service} linked ${block.uri}]` };
    return {
      type: 'text' as const,
      text: `[${service} answered with ${block.type} content, which Switch does not pass on yet]`,
    };
  });
  return {
    ...(answer.isError ? { isError: true } : {}),
    content,
    ...(answer.structuredContent ? { structuredContent: answer.structuredContent } : {}),
  };
}
