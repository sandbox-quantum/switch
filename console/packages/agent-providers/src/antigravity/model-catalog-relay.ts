import {
  createServer,
  request as httpRequest,
  type IncomingHttpHeaders,
  type IncomingMessage,
  type ServerResponse,
} from 'node:http';
import { request as httpsRequest } from 'node:https';
import type { AddressInfo } from 'node:net';
import { z } from 'zod';

/**
 * Where Google's agy sends its Business AI Code management calls, its model
 * catalog among them.
 */
export const BAIC_MANAGEMENT_URL = 'https://businessaicode.googleapis.com';

/** The variable that moves agy's Business AI Code management calls elsewhere. */
export const BAIC_MANAGEMENT_URL_VARIABLE = 'BAICODE_MANAGEMENT_ENDPOINT_URL';

/** Variables that already send agy's Business AI Code calls somewhere chosen on purpose. */
export const BAIC_URL_VARIABLES = [BAIC_MANAGEMENT_URL_VARIABLE, 'BAICODE_ENDPOINT_URL'] as const;

/** Headers that belong to one connection and are never passed along. */
const HOP_BY_HOP = new Set([
  'connection',
  'host',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'proxy-connection',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
]);

const ERROR_INFO = 'type.googleapis.com/google.rpc.ErrorInfo';

const googleError = z.object({
  error: z.object({
    details: z
      .array(z.looseObject({ '@type': z.string().optional(), reason: z.string().optional() }))
      .optional(),
  }),
});

/**
 * Google's answer when the account may not use the project it bills a call
 * to: it lacks `serviceusage.services.use` there (roles/aiplatform.user does
 * not grant it).
 */
function refusedUseOfProject(body: Buffer): boolean {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body.toString('utf8'));
  } catch {
    return false;
  }
  const answer = googleError.safeParse(parsed);
  return (
    answer.success &&
    (answer.data.error.details ?? []).some(
      (detail) => detail['@type'] === ERROR_INFO && detail.reason === 'USER_PROJECT_DENIED'
    )
  );
}

/** Google's answer for a service turned off in the project, which agy meets with its built-in catalog. */
const SERVICE_DISABLED = JSON.stringify({
  error: {
    code: 403,
    status: 'PERMISSION_DENIED',
    message:
      'Switch answered for Google: this account may not use the project for Business AI Code (USER_PROJECT_DENIED), so agy uses the model catalog built into it.',
    details: [
      {
        '@type': ERROR_INFO,
        reason: 'SERVICE_DISABLED',
        domain: 'googleapis.com',
        metadata: { service: 'businessaicode.googleapis.com' },
      },
    ],
  },
});

function forwardable(headers: IncomingHttpHeaders): Record<string, string | string[]> {
  const kept: Record<string, string | string[]> = {};
  for (const [name, value] of Object.entries(headers))
    if (value !== undefined && !HOP_BY_HOP.has(name)) kept[name] = value;
  return kept;
}

async function readAll(stream: IncomingMessage): Promise<Buffer> {
  const chunks: Buffer[] = [];
  for await (const chunk of stream) chunks.push(chunk as Buffer);
  return Buffer.concat(chunks);
}

export interface ModelCatalogRelay {
  /** The address agy is sent to instead of `upstream`. */
  url: string;
  close(): Promise<void>;
}

/**
 * A loopback relay for agy's Business AI Code management calls, for agy signed
 * in through Vertex AI.
 *
 * agy 1.5.30 asks Business AI Code for its model catalog (`fetchDefaultConfig`)
 * before it runs a model, billed to the Vertex project. Google refuses that
 * call unless the account may use the project, and the role a Vertex AI login
 * needs does not let it; agy then has no models and runs nothing. agy falls
 * back to the catalog built into it only when the service is turned off in the
 * project. The relay passes every call through to `upstream` unchanged and
 * answers only that refusal of the catalog as "turned off", so agy runs on its
 * built-in catalog, as agy 1.5.29 always did. An account that may use the
 * project keeps the live catalog and Business AI Code's admin controls.
 * `onRefused` is called the first time it answers so.
 */
export async function startModelCatalogRelay(options: {
  upstream: string;
  onRefused: () => void;
}): Promise<ModelCatalogRelay> {
  let refused = false;
  const fail = (outgoing: ServerResponse, error: Error) => {
    if (outgoing.headersSent) {
      outgoing.destroy(error);
      return;
    }
    outgoing.writeHead(502, { 'content-type': 'application/json' });
    outgoing.end(
      JSON.stringify({
        error: {
          code: 502,
          message: `Switch could not reach ${options.upstream}: ${error.message}`,
        },
      })
    );
  };
  const relay = (incoming: IncomingMessage, outgoing: ServerResponse) => {
    const target = new URL(incoming.url ?? '/', options.upstream);
    const catalog = target.pathname.endsWith(':fetchDefaultConfig');
    const headers = forwardable(incoming.headers);
    // A refusal is read before it is answered, so it must come back unencoded.
    if (catalog) delete headers['accept-encoding'];
    const send = target.protocol === 'https:' ? httpsRequest : httpRequest;
    const upstream = send(target, { method: incoming.method, headers }, (answer) => {
      const status = answer.statusCode ?? 502;
      if (!catalog || status !== 403) {
        outgoing.writeHead(status, forwardable(answer.headers));
        answer.pipe(outgoing);
        return;
      }
      readAll(answer).then(
        (body) => {
          if (!refusedUseOfProject(body)) {
            outgoing.writeHead(status, forwardable(answer.headers));
            outgoing.end(body);
            return;
          }
          if (!refused) {
            refused = true;
            options.onRefused();
          }
          outgoing.writeHead(403, { 'content-type': 'application/json; charset=UTF-8' });
          outgoing.end(SERVICE_DISABLED);
        },
        (error: Error) => fail(outgoing, error)
      );
    });
    upstream.on('error', (error) => fail(outgoing, error));
    incoming.pipe(upstream);
  };
  const server = createServer(relay);
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      server.off('error', reject);
      resolve();
    });
  });
  const { port } = server.address() as AddressInfo;
  return {
    url: `http://127.0.0.1:${port}`,
    close: () =>
      new Promise<void>((resolve, reject) => {
        server.close((error) => (error ? reject(error) : resolve()));
        server.closeAllConnections();
      }),
  };
}
