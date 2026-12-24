import { randomBytes, timingSafeEqual } from 'node:crypto';
import http from 'node:http';
import { z } from 'zod';
import type { Redactions } from './redaction';
import { serviceTokenAnswerSchema } from './service-access';
import { redactServiceToken } from './service-credential';
import { REPOSITORY } from './service-github';
import {
  serviceFallbackNotice,
  type ServiceNotices,
  missingRepositoryNotice,
  ungrantedRepositoryNotice,
} from './service-notices';
import type { HostAsk } from './session-channel';

/** How long a helper waits for its token: Switch may be refreshing the owner's sign-in. */
const ASK_TIMEOUT_MS = 90_000;
const MAX_BODY_BYTES = 32 * 1024;
const PATH = /^\/services\/([a-z0-9][a-z0-9-]{0,62})\/token$/;
/** How long Switch's final refusal is repeated before the agent host is asked again. */
export const ENDED_RECHECK_MS = 30_000;

/**
 * The services whose token a helper on the machine needs (`service-github.ts`).
 * Any other service's token stays in the session host, which calls the vendor
 * itself, so it is never served here, granted or not.
 */
export const MACHINE_HELPER_SERVICES: ReadonlySet<string> = new Set(['github']);

/** The session's endpoint as its helpers find it, in `SWITCH_SERVICE_ENDPOINT` and `SWITCH_SERVICE_BEARER`. */
export type ServiceEndpointServer = { url: string; token: string; close: () => Promise<void> };

/**
 * Where the helpers a session's CLI starts (Git's credential helper, the `gh`
 * wrapper) get the agent's service tokens: on loopback, behind a bearer
 * minted for this run, serving only the services granted when the session
 * started that have a machine helper (`MACHINE_HELPER_SERVICES`). Each ask
 * goes up the pipe to the agent host, which holds the tokens. A refusal that
 * ends the service's use (the grant gone, the connection changed) is repeated
 * to the helper for half a minute without asking again, then the agent host
 * is asked afresh, so a grant made again reaches the session.
 *
 * With `unavailable`, why the grants could not be read as the session
 * started, every request is refused with that reason.
 *
 * A request may name the repository it is for (`owner/name`); one the token
 * does not reach (`repositoryVisible`, asked once a repository per token) is
 * refused, as one outside the grant. A new token, which a changed grant
 * brings, is asked about again.
 *
 * A refusal is not the end of it: the helper then answers nothing and Git (or
 * `gh`) uses the machine's own sign-in, if it has one. Every refusal is
 * raised in `notices`, so that is said in the session rather than silent.
 */
export async function startServiceEndpoint(input: {
  services: string[];
  unavailable: string | null;
  ask: (ask: HostAsk) => Promise<unknown>;
  redactions: Redactions;
  notices: ServiceNotices;
  /** Whether a refused request falls back to the machine's own sign-in, as the notices say. */
  fallback: boolean;
  repositoryVisible: (token: string, repository: string) => Promise<boolean | null>;
  now: () => number;
}): Promise<ServiceEndpointServer> {
  const secret = randomBytes(32).toString('hex');
  const expected = Buffer.from(`Bearer ${secret}`);
  const ended = new Map<string, { reason: string; at: number }>();
  const visible = new Map<string, boolean>();
  let visibleFor: string | null = null;

  /** Whether the token reaches `repository`; when GitHub cannot say, it is taken to. */
  const reaches = async (token: string, repository: string): Promise<boolean> => {
    if (token !== visibleFor) {
      visible.clear();
      visibleFor = token;
    }
    const key = repository.toLowerCase();
    const known = visible.get(key);
    if (known !== undefined) return known;
    const checked = await input.repositoryVisible(token, repository);
    if (checked !== null) visible.set(key, checked);
    return checked ?? true;
  };

  const token = async (
    service: string,
    rejected: string | null,
    insufficient: string | null,
    repository: string | null
  ): Promise<{ status: number; body: Record<string, unknown>; notice?: string }> => {
    if (input.unavailable !== null)
      return {
        status: 403,
        body: {
          error: `Switch could not load this agent's grants when this session started (${input.unavailable}), so it hands out no ${service} token in this session. A new session loads them again.`,
        },
      };
    if (!input.services.includes(service))
      return {
        status: 404,
        body: {
          error: `This agent had no ${service} grant when this session started. A grant made since reaches the session when it next starts.`,
        },
      };
    if (!MACHINE_HELPER_SERVICES.has(service))
      return {
        status: 404,
        body: {
          error: `Switch hands no ${service} token to the tools a session runs.`,
        },
      };
    const end = ended.get(service);
    if (end !== undefined && input.now() - end.at < ENDED_RECHECK_MS)
      return { status: 403, body: { error: end.reason } };
    let timer: ReturnType<typeof setTimeout> | undefined;
    let raw: unknown;
    try {
      raw = await Promise.race([
        input.ask({ type: 'service-token', service, rejected, insufficient }),
        new Promise((_, reject) => {
          timer = setTimeout(
            () =>
              reject(new Error(`The agent host did not answer for a ${service} token in time.`)),
            ASK_TIMEOUT_MS
          );
        }),
      ]);
    } catch (error) {
      return {
        status: 503,
        body: { error: error instanceof Error ? error.message : String(error) },
      };
    } finally {
      clearTimeout(timer);
    }
    const answer = serviceTokenAnswerSchema.parse(raw);
    if (answer.kind === 'token') {
      ended.delete(service);
      redactServiceToken(input.redactions, answer.token);
      if (repository !== null && !(await reaches(answer.token, repository))) {
        const missing = answer.missing?.find(
          (entry) => entry.name !== null && entry.name.toLowerCase() === repository.toLowerCase()
        );
        if (missing)
          return {
            status: 403,
            body: {
              error: `${repository} is in this agent's ${service} grant, but Switch can't reach it now.`,
            },
            notice: missingRepositoryNotice(service, repository.toLowerCase(), missing.reason),
          };
        return {
          status: 403,
          body: { error: `${repository} is not in this agent's ${service} grant.` },
          notice: ungrantedRepositoryNotice(service, repository.toLowerCase(), input.fallback),
        };
      }
      return { status: 200, body: { token: answer.token, expires_at: answer.expiresAt } };
    }
    if (answer.final) {
      ended.set(service, { reason: answer.message, at: input.now() });
      return { status: 403, body: { error: answer.message } };
    }
    return { status: 503, body: { error: answer.message } };
  };

  const server = http.createServer((req, res) => {
    const reply = (status: number, body: Record<string, unknown>) => {
      if (res.headersSent) return;
      res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
      res.end(JSON.stringify(body));
    };
    const presented = Buffer.from(req.headers.authorization ?? '');
    if (presented.length !== expected.length || !timingSafeEqual(presented, expected)) {
      reply(401, { error: 'unauthorized' });
      return;
    }
    const match = PATH.exec(new URL(req.url ?? '/', 'http://127.0.0.1').pathname);
    if (!match) {
      reply(404, { error: 'not found' });
      return;
    }
    if (req.method !== 'POST') {
      reply(405, { error: 'method not allowed' });
      return;
    }
    const chunks: Buffer[] = [];
    let size = 0;
    req.on('data', (chunk: Buffer) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        reply(413, { error: 'request too large' });
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (res.headersSent) return;
      let body: unknown;
      try {
        body = JSON.parse(Buffer.concat(chunks).toString() || '{"rejected":null}');
      } catch {
        reply(400, { error: 'invalid request' });
        return;
      }
      const parsed = z
        .object({
          rejected: z.string().nullable(),
          // Absent from a helper from before it.
          insufficient: z.string().nullable().default(null),
          // `gh api` and the like name none; nor does the cloud's Git.
          repository: z.string().regex(REPOSITORY).nullable().default(null),
        })
        .safeParse(body);
      if (!parsed.success) {
        reply(400, { error: 'invalid request' });
        return;
      }
      const service = match[1]!;
      token(service, parsed.data.rejected, parsed.data.insufficient, parsed.data.repository).then(
        ({ status, body, notice }) => {
          // The helper falls back to the machine's own sign-in; say so.
          if (status !== 200)
            input.notices.raise(
              notice ?? serviceFallbackNotice(service, String(body.error), input.fallback)
            );
          reply(status, body);
        },
        (error: unknown) => {
          const message = error instanceof Error ? error.message : String(error);
          input.notices.raise(serviceFallbackNotice(service, message, input.fallback));
          reply(500, { error: message });
        }
      );
    });
  });
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      server.off('error', reject);
      resolve();
    });
  });
  const address = server.address();
  if (!address || typeof address === 'string') {
    server.close();
    throw new Error('The service endpoint has no port.');
  }
  return {
    url: `http://127.0.0.1:${address.port}`,
    token: secret,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}
