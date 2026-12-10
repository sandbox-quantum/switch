import { randomBytes } from 'crypto';
import * as http from 'http';
import type { GitHubAppManifestForm } from '@shared/core/switch-servers/connector-apps';

/**
 * Creating the server's GitHub App from Switch's manifest, from Switch
 * Console. GitHub's form takes the manifest only as a browser's POST, and
 * sends the person back with a one-time code, so a listener on this
 * computer does both: `/start/<nonce>` posts the manifest from the person's
 * browser, once, and `/created` takes the code, but only with the state it
 * sent. Only requests addressed to 127.0.0.1 itself are answered, so a web
 * page can't reach the listener through a name that resolves to it.
 */

const TIMEOUT_MS = 15 * 60_000;

export class ManifestFlowCancelledError extends Error {
  constructor() {
    super('Creating the GitHub App was cancelled.');
  }
}

function escape(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function page(title: string, body: string, script = ''): string {
  return (
    '<!doctype html><html lang="en"><meta charset="utf-8">' +
    `<title>${escape(title)}</title>` +
    '<body style="font-family: system-ui, sans-serif; max-width: 32rem; margin: 4rem auto; padding: 0 1rem">' +
    `<h1 style="font-size: 1.25rem">${escape(title)}</h1>${body}${script}</body></html>`
  );
}

/** The page that posts the manifest to GitHub as soon as it loads. */
export function startPage(form: GitHubAppManifestForm, state: string): string {
  const action = `${form.action}?state=${encodeURIComponent(state)}`;
  return page(
    'Opening GitHub…',
    `<form method="post" action="${escape(action)}">` +
      `<input type="hidden" name="manifest" value="${escape(JSON.stringify(form.manifest))}">` +
      '<p>Switch is sending GitHub the App to create.</p>' +
      '<button type="submit">Continue to GitHub</button></form>',
    '<script>document.forms[0].submit()</script>'
  );
}

export interface ManifestFlowSteps<T> {
  /** Ask the server for the form to post, with where GitHub sends the person back. */
  start: (redirectUrl: string) => Promise<GitHubAppManifestForm>;
  /** Open the person's browser. */
  open: (url: string) => Promise<void>;
  /** Trade the code GitHub sent back for the App, and save it. */
  convert: (code: string) => Promise<T>;
  /** Whether the person gave up. Ignored once the code is being traded: by
   * then GitHub has made the App, and only saving it keeps its keys. */
  signal: AbortSignal;
  timeoutMs?: number;
}

/**
 * Run one manifest flow to the end: the App saved, or why not. A code that
 * comes back with another state is refused and the flow waits on, so a
 * stray request can't end it or slip in someone else's App.
 */
export function runManifestFlow<T>(steps: ManifestFlowSteps<T>): Promise<T> {
  const state = randomBytes(24).toString('base64url');
  const startPath = `/start/${randomBytes(18).toString('base64url')}`;
  let form: GitHubAppManifestForm | null = null;
  let started = false;
  let converting = false;
  let host = '';

  return new Promise<T>((resolve, reject) => {
    let settled = false;
    const finish = (outcome: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      steps.signal.removeEventListener('abort', onAbort);
      outcome();
      setTimeout(() => server.close(), 1000);
    };
    const onAbort = () => {
      if (!converting) finish(() => reject(new ManifestFlowCancelledError()));
    };

    const server = http.createServer((req, res) => {
      const url = new URL(req.url ?? '/', 'http://127.0.0.1');
      const send = (status: number, html: string) =>
        res
          .writeHead(status, {
            'Content-Type': 'text/html; charset=utf-8',
            'Cache-Control': 'no-store',
            'Referrer-Policy': 'no-referrer',
          })
          .end(html);
      if (req.headers.host !== host) {
        send(421, page('Not found', ''));
        return;
      }
      if (url.pathname === startPath && form !== null && !started) {
        started = true;
        send(200, startPage(form, state));
        return;
      }
      if (url.pathname !== '/created') {
        send(404, page('Not found', ''));
        return;
      }
      const code = url.searchParams.get('code');
      if (converting) {
        send(
          409,
          page('Already saving', '<p>Switch Console is saving this App. Go back to it.</p>')
        );
        return;
      }
      if (url.searchParams.get('state') !== state || code === null || settled) {
        send(
          400,
          page(
            'This isn’t the GitHub App Switch Console asked for',
            '<p>Nothing was saved. Start again from Switch Console.</p>'
          )
        );
        return;
      }
      if (steps.signal.aborted) {
        send(409, page('Cancelled', '<p>Setup was cancelled in Switch Console.</p>'));
        onAbort();
        return;
      }
      converting = true;
      steps.convert(code).then(
        (result) => {
          send(
            200,
            page('GitHub is set up', '<p>You can close this tab and go back to Switch Console.</p>')
          );
          finish(() => resolve(result));
        },
        (error: unknown) => {
          const message = error instanceof Error ? error.message : String(error);
          send(
            502,
            page(
              'GitHub isn’t set up',
              `<p>${escape(message)}</p><p>Go back to Switch Console.</p>`
            )
          );
          finish(() => reject(error instanceof Error ? error : new Error(message)));
        }
      );
    });

    const timer = setTimeout(
      () => finish(() => reject(new Error('GitHub didn’t send you back in time. Start again.'))),
      steps.timeoutMs ?? TIMEOUT_MS
    );
    steps.signal.addEventListener('abort', onAbort);
    server.on('error', (error) => finish(() => reject(error)));

    server.listen(0, '127.0.0.1', () => {
      const port = (server.address() as { port: number }).port;
      host = `127.0.0.1:${port}`;
      const origin = `http://${host}`;
      steps
        .start(`${origin}/created`)
        .then((started) => {
          form = started;
          return steps.open(`${origin}${startPath}`);
        })
        .catch((error: unknown) =>
          finish(() => reject(error instanceof Error ? error : new Error(String(error))))
        );
    });
  });
}
