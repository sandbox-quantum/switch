/**
 * Giving a machine a Claude login through Google Vertex AI: a service account
 * key, pasted or picked, which the form recommends, or the user's own Google
 * sign-in, read from this computer, which it warns gives the machine all of
 * their Google Cloud access.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const giveMachineLogin = vi.hoisted(() => vi.fn());
const machineLoginOutcome = vi.hoisted(() => vi.fn());
const machineSealingKey = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    featureFlags: { get: async () => ({ success: false }) },
    managedAgents: {
      giveMachineLogin,
      machineLoginOutcome,
      machineSealingKey,
      localClaudeUsesVertex: async () => false,
    },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

import {
  providerLoginKinds,
  supportWithFlag,
} from '@switch-console/chat-ui/model/provider-catalogue';
import { GiveMachineLogin } from '@renderer/features/locations/components/add-agent-modal/give-machine-login';
import type { OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import { providerSupport } from '@shared/core/providers/agent-provider-registry';
import '@renderer/index.css';

const KEY = JSON.stringify({
  type: 'service_account',
  client_email: 'a@b.iam.gserviceaccount.com',
  private_key: 'not-a-real-key',
});

const FINGERPRINT = '6668 7aad f862 bd77 6c8f c18b 8e9f 8e20';

const MACHINE: OwnedMachine = {
  id: 'controller-1',
  name: 'cloud-box',
  kind: 'ec2',
  state: 'online',
  providers: [],
  acceptsLogins: true,
  browserSignIn: true,
  cloud: true,
  workspacesDir: null,
  os: null,
  lastSeenAt: null,
  local: null,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  giveMachineLogin.mockReset().mockResolvedValue({ operationId: 'op-1' });
  machineLoginOutcome.mockReset().mockResolvedValue({ state: 'succeeded' });
  machineSealingKey
    .mockReset()
    .mockResolvedValue({ state: 'verified', fingerprint: FINGERPRINT, source: 'pinned' });
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <GiveMachineLogin
          serverId="server-1"
          machine={MACHINE}
          provider="claude"
          onClose={() => {}}
          ready={async () => {}}
        />
      </QueryClientProvider>
    )
  );
  await settle();
  return container;
}

async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) await act(async () => await Promise.resolve());
}

function byLabel<T extends HTMLElement>(el: HTMLElement, label: string): T {
  const found = el.querySelector<T>(`[aria-label="${label}"]`);
  expect(found, `nothing labelled ${label}`).not.toBeNull();
  return found!;
}

function button(el: HTMLElement, text: string): HTMLButtonElement {
  const found = [...el.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === text
  );
  expect(found, `no ${text} button`).toBeDefined();
  return found!;
}

async function click(element: HTMLElement): Promise<void> {
  await act(async () => element.click());
  await settle();
}

/** Types into a React-controlled field: sets the value as the browser would, then fires input. */
async function type(field: HTMLInputElement | HTMLTextAreaElement, value: string): Promise<void> {
  const prototype =
    field instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function chooseVertex(el: HTMLElement): Promise<void> {
  await click(byLabel(el, 'Vertex AI'));
}

describe('giving a machine a Claude login through Vertex AI', () => {
  it('offers Vertex AI as a third Claude login', () => {
    // Amazon Bedrock follows only where the server's additional_agent_providers is on.
    expect(
      providerLoginKinds(supportWithFlag(providerSupport('claude'), false), true).map(
        (kind) => kind.label
      )
    ).toEqual(['Setup token', 'API key', 'Vertex AI']);
    expect(providerLoginKinds(providerSupport('claude'), true).map((kind) => kind.label)).toEqual([
      'Setup token',
      'API key',
      'Vertex AI',
      'Amazon Bedrock',
    ]);
    expect(
      providerLoginKinds(providerSupport('codex'), true).map((kind) => kind.value)
    ).not.toContain('vertex');
  });

  it('offers Vertex AI to Antigravity beside this computer’s sign-in', () => {
    // A Gemini API key follows only where the server's additional_agent_providers is on.
    expect(
      providerLoginKinds(supportWithFlag(providerSupport('antigravity'), false), true).map(
        (kind) => kind.label
      )
    ).toEqual(["This computer's sign-in", 'Vertex AI']);
    expect(
      providerLoginKinds(providerSupport('antigravity'), true).map((kind) => kind.label)
    ).toEqual(["This computer's sign-in", 'Vertex AI', 'Gemini API key']);
  });

  it('recommends a service account key, and sends a pasted one with the project and region', async () => {
    const el = await render();
    await chooseVertex(el);

    expect(byLabel(el, 'Service account key (recommended)').getAttribute('aria-pressed')).toBe(
      'true'
    );
    expect(el.textContent).toContain('roles/aiplatform.user');
    expect(el.textContent).not.toContain('all of your Google Cloud access');
    expect(byLabel<HTMLInputElement>(el, 'Google Cloud project').value).toBe('');
    expect(byLabel<HTMLInputElement>(el, 'Region').value).toBe('global');
    expect(button(el, 'Sign in').disabled).toBe(true);

    await type(byLabel<HTMLTextAreaElement>(el, 'Service account key'), KEY);
    await type(byLabel<HTMLInputElement>(el, 'Google Cloud project'), 'acme-ai');
    await type(byLabel<HTMLInputElement>(el, 'Region'), 'us-east5');
    await click(button(el, 'Sign in'));

    expect(giveMachineLogin).toHaveBeenCalledWith({
      serverId: 'server-1',
      machineId: 'controller-1',
      provider: 'claude',
      login: {
        source: 'vertex',
        project: 'acme-ai',
        region: 'us-east5',
        credentials: { from: 'key', json: KEY },
      },
      fingerprint: FINGERPRINT,
    });
    expect(el.textContent).toContain('Claude Code signs in on cloud-box.');
  });

  it('reads a picked key file', async () => {
    const el = await render();
    await chooseVertex(el);

    const input = byLabel<HTMLInputElement>(el, 'Service account key file');
    const files = new DataTransfer();
    files.items.add(new File([KEY], 'vertex-sa.json', { type: 'application/json' }));
    await act(async () => {
      input.files = files.files;
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await vi.waitFor(async () => {
      await settle();
      expect(byLabel<HTMLTextAreaElement>(el, 'Service account key').value).toBe(KEY);
    });
    expect(el.textContent).toContain('Read vertex-sa.json');
    await type(byLabel<HTMLInputElement>(el, 'Google Cloud project'), 'acme-ai');
    await click(button(el, 'Sign in'));
    expect(giveMachineLogin.mock.calls[0]![0].login.credentials).toEqual({
      from: 'key',
      json: KEY,
    });
  });

  it("warns that the user's own Google sign-in, read from this computer, gives all of their access, and sends it", async () => {
    const el = await render();
    await chooseVertex(el);
    await click(byLabel(el, 'Your Google Cloud sign-in'));

    expect(el.querySelector('[role="note"]')?.textContent).toContain(
      'This gives cloud-box all of your Google Cloud access'
    );
    expect(el.querySelector('[aria-label="Service account key"]')).toBeNull();
    await type(byLabel<HTMLInputElement>(el, 'Google Cloud project'), 'acme-ai');
    expect(button(el, 'Sign in').disabled).toBe(false);

    await click(button(el, 'Sign in'));
    expect(giveMachineLogin.mock.calls[0]![0].login).toEqual({
      source: 'vertex',
      project: 'acme-ai',
      region: 'global',
      credentials: { from: 'this-computer' },
    });
  });

  it('shows why this computer has no Google sign-in to give', async () => {
    giveMachineLogin.mockRejectedValue(
      new Error(
        'This computer has no Google sign-in. Run `gcloud auth application-default login` on this computer first.'
      )
    );
    const el = await render();
    await chooseVertex(el);
    await click(byLabel(el, 'Your Google Cloud sign-in'));
    await type(byLabel<HTMLInputElement>(el, 'Google Cloud project'), 'acme-ai');
    await click(button(el, 'Sign in'));

    expect(el.querySelector('[role="alert"]')?.textContent).toContain(
      'Run `gcloud auth application-default login` on this computer first.'
    );
    expect(machineLoginOutcome).not.toHaveBeenCalled();
  });

  it('needs a project and a region', async () => {
    const el = await render();
    await chooseVertex(el);
    await click(byLabel(el, 'Your Google Cloud sign-in'));
    expect(byLabel<HTMLInputElement>(el, 'Google Cloud project').placeholder).toBe(
      'my-gcp-project'
    );
    expect(button(el, 'Sign in').disabled).toBe(true);
    await type(byLabel<HTMLInputElement>(el, 'Google Cloud project'), ' ');
    expect(button(el, 'Sign in').disabled).toBe(true);
  });
});
