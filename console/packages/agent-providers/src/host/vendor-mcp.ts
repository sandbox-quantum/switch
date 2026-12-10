import { randomBytes } from 'node:crypto';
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
import type { HiddenSecret } from './agent-secrets';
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
        const vendor = new VendorServer(
          grant.service,
          server,
          grant.listed_tools,
          grant.vendor_read_only,
          grant.withheld_tools,
          {
            ...input,
            credential: (rejected) => vendorCredential(grant.service, input, rejected),
            origin: null,
          }
        );
        const served = await serveOnLoopback(vendor, input.describe);
        closers.push(served.close);
        specs[server.name] = served.spec;
      }
    }
  } catch (error) {
    await Promise.all(closers.map((close) => close()));
    throw error;
  }
  return { specs, close: async () => void (await Promise.all(closers.map((close) => close()))) };
}

/** The MCP server name a hidden secret's server is given in the coding tool. */
export function secretServerName(secretName: string): string {
  return `secret-${secretName.toLowerCase()}`;
}

/**
 * The custom MCP servers the agent's hidden secrets are sent to, served to
 * this session's CLI on loopback as vendor servers are. The secret never
 * reaches the CLI: its header is rendered here on every request, and a
 * request goes only to the origin of the server's URL as it was sealed, with
 * redirects refused. Each value is added to `redactions` before anything
 * is sent.
 */
export async function startSecretServers(input: {
  secrets: HiddenSecret[];
  redactions: Redactions;
  listTimeoutMs: number;
  callTimeoutMs: number;
  fetch: typeof fetch;
  describe: DescribeTools;
}): Promise<VendorServers> {
  const specs: Record<string, HttpMcpServerSpec> = {};
  const closers: (() => Promise<void>)[] = [];
  try {
    for (const { scope, value } of input.secrets) {
      input.redactions.add(value);
      const name = secretServerName(scope.name);
      const placeholder = `{${scope.name}}`;
      const vendor = new VendorServer(
        name,
        { name, url: scope.url, headers: { [scope.headerName]: scope.headerTemplate } },
        null,
        false,
        [],
        {
          ...input,
          credential: async (rejected) => {
            if (rejected !== null)
              throw new Error(`The MCP server at ${scope.url} refused the secret ${scope.name}.`);
            return {
              token: value,
              render: (template) => template.split(placeholder).join(value),
            };
          },
          // `secretOrigin`, which this module cannot import: sealed-secret imports it.
          origin: new URL(scope.url).origin,
        }
      );
      const served = await serveOnLoopback(vendor, input.describe);
      closers.push(served.close);
      specs[name] = served.spec;
    }
  } catch (error) {
    await Promise.all(closers.map((close) => close()));
    throw error;
  }
  return { specs, close: async () => void (await Promise.all(closers.map((close) => close()))) };
}

/** `vendor` on loopback, behind a bearer minted for this run. */
async function serveOnLoopback(
  vendor: VendorServer,
  describe: DescribeTools
): Promise<{ spec: HttpMcpServerSpec; close: () => Promise<void> }> {
  const bearer = randomBytes(32).toString('hex');
  const served = await serveMcpOverHttp(bearer, {
    listTools: async () => describe(await vendor.listTools()),
    callTool: (name, args) => vendor.callTool(name, args),
  });
  return {
    spec: { transport: 'http', url: served.url, headers: { Authorization: `Bearer ${bearer}` } },
    close: served.close,
  };
}

/** A service token asked of the agent host, its secrets added to `redactions`. */
async function vendorCredential(
  service: string,
  deps: {
    ask: (ask: HostAsk) => Promise<unknown>;
    redactions: Redactions;
    notices: ServiceNotices;
  },
  rejected: string | null
): Promise<ServiceCredential> {
  const answer = serviceTokenAnswerSchema.parse(
    await deps.ask({ type: 'service-token', service, rejected })
  );
  if (answer.kind === 'refused') {
    // The CLI shows the server with no tools and no reason; the session says why.
    deps.notices.raise(serviceFallbackNotice(service, answer.message, false));
    throw new Error(answer.message);
  }
  return redactServiceToken(deps.redactions, answer.token);
}

/** What a vendor call is made with: a token and the templates it fills in. */
type Credential = Pick<ServiceCredential, 'token' | 'render'>;

/** Withheld tool names a vendor was seen not to list, said once per host. */
const missingWithheldSaid = new Set<string>();

class VendorServer {
  constructor(
    private readonly service: string,
    private readonly server: VendorMcpServer,
    /** The only tools offered, where Switch lists them by level; null for all. */
    private readonly listed: readonly string[] | null,
    /** Offer only the tools the vendor annotates `readOnlyHint: true`. */
    private readonly vendorReadOnly: boolean,
    /** Never offered, whatever the vendor's label says. */
    private readonly withheld: readonly string[],
    private readonly deps: {
      /** The credential to call with; `rejected` is one the vendor just refused. */
      credential: (rejected: string | null) => Promise<Credential>;
      /** The only origin a request may go to; null for any address the credential renders. */
      origin: string | null;
      listTimeoutMs: number;
      callTimeoutMs: number;
      fetch: typeof fetch;
    }
  ) {}

  /** The vendor's read-only tools as it last listed them, while `vendorReadOnly`. */
  private readOnlyNames: Set<string> | null = null;

  async listTools(): Promise<ToolDefinition[]> {
    return this.withVendor(this.deps.listTimeoutMs, 'list its tools', async (client) => {
      const tools: ToolDefinition[] = [];
      let cursor: string | undefined;
      const readOnly = new Set<string>();
      const listed = new Set<string>();
      do {
        const page = await client.listTools(cursor === undefined ? {} : { cursor });
        for (const tool of page.tools) {
          listed.add(tool.name);
          if (tool.annotations?.readOnlyHint === true) readOnly.add(tool.name);
          if (!this.offers(tool.name, readOnly)) continue;
          tools.push({
            name: tool.name,
            description: tool.description ?? '',
            inputSchema: tool.inputSchema as Record<string, unknown>,
          });
        }
        cursor = page.nextCursor;
      } while (cursor !== undefined);
      this.readOnlyNames = readOnly;
      this.sayMissingWithheld(listed);
      return tools;
    });
  }

  async callTool(name: string, args: Record<string, unknown>): Promise<ToolResult> {
    if (this.vendorReadOnly && this.readOnlyNames === null) await this.listTools();
    if (!this.offers(name, this.readOnlyNames))
      return {
        isError: true,
        content: [
          {
            type: 'text',
            text: `${name} is not one of the ${this.service} tools this agent's grant offers. Its owner can change the grant in Switch Console.`,
          },
        ],
      };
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

  private offers(name: string, readOnly: ReadonlySet<string> | null): boolean {
    if (this.withheld.includes(name)) return false;
    if (this.listed !== null && !this.listed.includes(name)) return false;
    return !this.vendorReadOnly || (readOnly !== null && readOnly.has(name));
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
      const credential: Credential = await withinSignal(
        this.deps.credential(rejected),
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

  private async connected<T>(
    credential: Credential,
    signal: AbortSignal,
    exchange: (client: Client) => Promise<T>
  ): Promise<T> {
    const url = new URL(credential.render(this.server.url));
    const problem = vendorAddressProblem(url);
    if (problem !== null)
      throw new Error(
        `${this.service}'s MCP server ${this.server.name} ${problem} once its address is filled in.`
      );
    const headers = Object.fromEntries(
      Object.entries(this.server.headers).map(([name, template]) => [
        name,
        credential.render(template),
      ])
    );
    const transport = new StreamableHTTPClientTransport(url, {
      requestInit: { headers },
      fetch: guardedFetch(this.deps.fetch, this.deps.origin, signal),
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

/**
 * `fetchImpl` with redirects refused and `signal` added, refusing before it
 * is sent any request to another origin than `origin`, where that is set.
 */
export function guardedFetch(
  fetchImpl: typeof fetch,
  origin: string | null,
  signal: AbortSignal
): typeof fetch {
  return async (target, init) => {
    const to = new URL(target instanceof Request ? target.url : target).origin;
    if (origin !== null && to !== origin)
      throw new Error(`A request to ${to} was refused: this server may only reach ${origin}.`);
    return fetchImpl(target, {
      ...init,
      redirect: 'error',
      signal: init?.signal ? AbortSignal.any([init.signal, signal]) : signal,
    });
  };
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
