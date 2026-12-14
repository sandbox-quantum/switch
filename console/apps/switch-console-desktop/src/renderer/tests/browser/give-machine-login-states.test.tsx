import { GiveMachineLogin } from '@switch-console/chat-ui/components/give-machine-login';
import type { OperationOutcome } from '@switch-console/chat-ui/components/give-machine-login';
/**
 * Giving a machine a provider login typed in or picked, as the form draws it
 * while the machine checks it and once it signs in: the login stays in its
 * field, greyed, while checked, and once signed in the form keeps only the
 * outcome and Done. Saves a screenshot of each under the app's gitignored
 * `build/acceptance/key-form/`.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { page } from 'vitest/browser';
import '@renderer/index.css';

const SHOTS = '../../../../build/acceptance/key-form';
// `VITE_SHOT_PREFIX=before` names the shots of a build without this form's change, to compare.
const PREFIX = import.meta.env.VITE_SHOT_PREFIX ?? 'after';

let container: HTMLDivElement | null = null;
let root: Root | null = null;
let outcome: OperationOutcome = { state: 'pending' };

beforeEach(async () => {
  await page.viewport(720, 640);
  outcome = { state: 'pending' };
  container = document.createElement('div');
  container.style.padding = '16px';
  container.style.width = '640px';
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
});

async function settle(ms = 50) {
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
  await act(async () => await new Promise((resolve) => setTimeout(resolve, ms)));
}

async function render(props: Partial<React.ComponentProps<typeof GiveMachineLogin>>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <GiveMachineLogin
          machineName="Switch Cloud"
          provider="opencode"
          providerName="OpenCode"
          account="ChatGPT"
          kinds={[{ value: 'api-key', label: 'OpenCode Go API key' }]}
          modelKey={null}
          thisComputer={false}
          browser={null}
          browserNote={null}
          queryKey={['shots']}
          give={async () => 'op-1'}
          outcome={async () => outcome}
          withdraw={async () => {}}
          failureText={(_error, fallback) => fallback}
          sealing={null}
          onClose={() => {}}
          {...props}
        />
      </QueryClientProvider>
    )
  );
  await settle();
}

function type(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement : HTMLInputElement;
  Object.getOwnPropertyDescriptor(proto.prototype, 'value')!.set!.call(el, value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
}

async function pick(label: string, name: string, content: string) {
  const input = container!.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!;
  const files = new DataTransfer();
  files.items.add(new File([content], name, { type: 'application/json' }));
  input.files = files.files;
  await act(async () => input.dispatchEvent(new Event('change', { bubbles: true })));
  await settle(100);
}

async function signIn() {
  const button = [...container!.querySelectorAll('button')].find(
    (b) => b.textContent === 'Sign in'
  )!;
  await act(async () => button.click());
  await settle(200);
}

async function shot(name: string) {
  await page.screenshot({ path: `${SHOTS}/${PREFIX}-${name}.png`, element: container! });
}

async function succeed() {
  outcome = { state: 'succeeded' };
  await act(async () => await new Promise((resolve) => setTimeout(resolve, 1800)));
  await settle();
}

describe('a login given to a machine, checked and then taken up', () => {
  it('a typed key', async () => {
    await render({});
    type(
      container!.querySelector('input[aria-label="OpenCode Go API key"]')!,
      'oc_sk_0123456789abcdef'
    );
    await settle();
    await signIn();
    expect(
      container!.querySelector<HTMLInputElement>('input[aria-label="OpenCode Go API key"]')?.value
    ).toBe('oc_sk_0123456789abcdef');
    await shot('key-checking');
    await succeed();
    expect(container!.textContent).toContain('OpenCode signs in on Switch Cloud.');
    expect(container!.querySelector('input[aria-label="OpenCode Go API key"]')).toBeNull();
    await shot('key-signed-in');
  });

  it('Vertex AI with a service account key', async () => {
    await render({
      provider: 'claude',
      providerName: 'Claude Code',
      machineName: 'laptop',
      kinds: [{ value: 'vertex', label: 'Vertex AI' }],
    });
    await pick(
      'Service account key file',
      'vertex-key.json',
      '{"type":"service_account","project_id":"p"}'
    );
    type(container!.querySelector('input[aria-label="Google Cloud project"]')!, 'my-gcp-project');
    await settle();
    await signIn();
    await shot('vertex-checking');
    await succeed();
    await shot('vertex-signed-in');
  });

  it('a sign-in file', async () => {
    await render({
      provider: 'codex',
      providerName: 'Codex',
      machineName: 'laptop',
      kinds: [{ value: 'auth-json', label: 'Sign-in file' }],
    });
    await pick(
      'Codex sign-in file',
      'auth.json',
      '{"tokens":{"access_token":"x","refresh_token":"y"}}'
    );
    await signIn();
    await shot('file-checking');
    await succeed();
    await shot('file-signed-in');
  });
});
