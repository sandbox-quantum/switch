/**
 * Settings → Message routing as Console draws it: the routing every room
 * that hasn't chosen its own follows, and where Auto-route's picks come from.
 * The model is the server's. On a self-hosted server the workspace may use
 * its own endpoint instead, tested before it is saved; on Switch Cloud there
 * is no endpoint and no model to pick. Each state saves a screenshot under
 * the app's gitignored `build/acceptance/message-routing/`.
 */
import type { DecisionSettings } from '@switch-console/chat-ui/contracts/decision-routing';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { page } from 'vitest/browser';

const switchServers = vi.hoisted(() => ({
  getDecisionSettings: vi.fn(),
  updateDecisionSettings: vi.fn(),
  testDecisionSettings: vi.fn(),
  getDefaultRouting: vi.fn(),
  setDefaultRouting: vi.fn(),
}));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { switchServers },
}));

import '@renderer/index.css';
import { DecisionRoutingSection } from '@renderer/features/admin/decision-routing-section';
import { ThemeContext } from '@renderer/lib/providers/theme-provider';

const SHOTS = '../../../../build/acceptance/message-routing';

const SELF_HOSTED: DecisionSettings = {
  backend: 'server_default',
  endpoint: null,
  hasKey: false,
  threshold: null,
  endpointAllowed: true,
  serverDefault: { label: 'Qwen3 235B (Bedrock)', model: 'qwen3-235b' },
};

const CLOUD: DecisionSettings = { ...SELF_HOSTED, endpointAllowed: false };

const OWN_ENDPOINT: DecisionSettings = {
  ...SELF_HOSTED,
  backend: 'endpoint',
  endpoint: 'https://decide.example.com',
  hasKey: true,
  threshold: 0.6,
};

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(async () => {
  await page.viewport(1000, 1400);
  for (const mock of Object.values(switchServers)) mock.mockReset();
  switchServers.getDefaultRouting.mockResolvedValue({
    kind: 'loaded',
    routing: { mode: null, serverDefault: null },
  });
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(settings: DecisionSettings | { kind: string }): Promise<HTMLElement> {
  switchServers.getDecisionSettings.mockResolvedValue(
    'kind' in settings ? settings : { kind: 'loaded', settings }
  );
  container = document.createElement('div');
  container.style.width = '820px';
  container.style.padding = '24px';
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <ThemeContext.Provider
        value={{
          theme: 'emlight',
          effectiveTheme: 'emlight',
          setTheme: () => {},
          toggleTheme: () => {},
        }}
      >
        <DecisionRoutingSection workspaceId="ws-1" />
      </ThemeContext.Provider>
    )
  );
  for (let i = 0; i < 5; i++) await act(async () => await Promise.resolve());
  return container;
}

async function shot(el: HTMLElement, name: string): Promise<void> {
  for (const node of el.querySelectorAll<HTMLElement>('*')) node.style.transition = 'none';
  await page.screenshot({ path: `${SHOTS}/${name}.png`, element: el });
}

function radio(el: HTMLElement, name: string | RegExp): HTMLElement {
  const found = [...el.querySelectorAll<HTMLElement>('[role="radio"]')].find((candidate) => {
    const text =
      document.getElementById(candidate.getAttribute('aria-labelledby') ?? '')?.textContent ?? '';
    return typeof name === 'string' ? text === name : name.test(text);
  });
  if (!found) throw new Error(`no choice ${name}`);
  return found;
}

function radios(el: HTMLElement, group: string): string[] {
  const holder = el.querySelector(`[aria-label="${group}"][role="radiogroup"]`);
  return [...(holder?.querySelectorAll<HTMLElement>('[role="radio"]') ?? [])].map(
    (candidate) =>
      document.getElementById(candidate.getAttribute('aria-labelledby') ?? '')?.textContent ?? ''
  );
}

function checked(el: HTMLElement, name: string | RegExp): boolean {
  return radio(el, name).getAttribute('aria-checked') === 'true';
}

function button(el: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...el.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === text
  );
}

async function type(field: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

it('on Switch Cloud shows the default routing and the model, with nothing to pick', async () => {
  const el = await render(CLOUD);
  await vi.waitFor(() => expect(el.textContent).toContain('Switch chooses the model.'));

  expect(radios(el, 'Default routing')).toEqual([
    'Server default',
    'Auto-route',
    'Follow-ups',
    'Mentions only',
  ]);
  expect(checked(el, 'Server default')).toBe(true);
  expect(el.textContent).toContain(
    'Auto-route uses Qwen3 235B (Bedrock). Switch chooses the model.'
  );
  expect(el.textContent).toContain('Model qwen3-235b.');
  expect(el.querySelector('#decision-endpoint')).toBeNull();
  expect(button(el, 'Test')).toBeUndefined();
  expect(button(el, 'Save')).toBeUndefined();
  expect(el.textContent).not.toMatch(/Haiku|Gemini|d3-mini|Your own endpoint/);
  await shot(el, '01-cloud-server-default');
});

it('changes the workspace default, and shows what the server stored', async () => {
  switchServers.setDefaultRouting.mockResolvedValue({
    kind: 'saved',
    routing: { mode: 'follow_ups', serverDefault: null },
  });
  const el = await render(CLOUD);
  await vi.waitFor(() => expect(radios(el, 'Default routing').length).toBe(4));

  await act(async () => radio(el, 'Follow-ups').click());

  expect(switchServers.setDefaultRouting).toHaveBeenCalledWith({
    workspaceId: 'ws-1',
    mode: 'follow_ups',
  });
  await vi.waitFor(() => expect(checked(el, 'Follow-ups')).toBe(true));
  await shot(el, '02-cloud-default-follow-ups');

  switchServers.setDefaultRouting.mockResolvedValue({
    kind: 'saved',
    routing: { mode: null, serverDefault: null },
  });
  await act(async () => radio(el, 'Server default').click());
  expect(switchServers.setDefaultRouting).toHaveBeenLastCalledWith({
    workspaceId: 'ws-1',
    mode: null,
  });
  await vi.waitFor(() => expect(checked(el, 'Server default')).toBe(true));
});

it('on a self-hosted server offers the server’s model or an own endpoint', async () => {
  const el = await render(SELF_HOSTED);
  await vi.waitFor(() => expect(el.textContent).toContain('the model this server runs'));

  expect(radios(el, 'Where decisions come from')).toEqual([
    'This server’s model: Qwen3 235B (Bedrock)',
    'Your own endpoint',
  ]);
  expect(checked(el, /^This server’s model/)).toBe(true);
  expect(button(el, 'Save')!.disabled).toBe(true);
  expect(button(el, 'Test')!.disabled).toBe(false);
  await shot(el, '03-self-hosted-server-default');
});

it('tests and saves an own endpoint on a self-hosted server', async () => {
  switchServers.testDecisionSettings.mockResolvedValue({
    kind: 'tested',
    outcome: {
      ok: true,
      agent: 'deploy-bot',
      modelChoice: 'A',
      confidence: 0.93,
      latencyMs: 420,
      backend: 'endpoint',
      error: null,
    },
  });
  switchServers.updateDecisionSettings.mockResolvedValue({ kind: 'saved', settings: OWN_ENDPOINT });
  const el = await render(SELF_HOSTED);
  await vi.waitFor(() => expect(radios(el, 'Where decisions come from').length).toBe(2));

  await act(async () => radio(el, 'Your own endpoint').click());
  await type(
    el.querySelector<HTMLInputElement>('#decision-endpoint')!,
    'https://decide.example.com'
  );
  await type(el.querySelector<HTMLInputElement>('#decision-key')!, 'placeholder-key');
  await act(async () => button(el, 'Test')!.click());
  await vi.waitFor(() =>
    expect(el.textContent).toContain('Picked deploy-bot · confidence 0.93 · 0.42 s')
  );
  const input = {
    backend: 'endpoint',
    endpoint: 'https://decide.example.com',
    apiKey: 'placeholder-key',
    threshold: null,
  };
  expect(switchServers.testDecisionSettings).toHaveBeenCalledWith({ workspaceId: 'ws-1', input });
  await shot(el, '04-self-hosted-own-endpoint-tested');

  await act(async () => button(el, 'Save')!.click());
  expect(switchServers.updateDecisionSettings).toHaveBeenCalledWith({ workspaceId: 'ws-1', input });
  await vi.waitFor(() => expect(el.textContent).toContain('Saved.'));
  expect(el.textContent).toContain(
    'Auto-route asks this workspace’s own endpoint (https://decide.example.com).'
  );
  expect(el.textContent).toContain('(a key is stored)');
  await shot(el, '05-self-hosted-own-endpoint-saved');
});

it('says plainly when the server refuses an own endpoint, and then hides it', async () => {
  switchServers.updateDecisionSettings.mockResolvedValue({
    kind: 'refused',
    refusal: { code: 'endpoint_not_allowed', message: 'endpoint_not_allowed' },
  });
  const el = await render(SELF_HOSTED);
  await vi.waitFor(() => expect(radios(el, 'Where decisions come from').length).toBe(2));
  switchServers.getDecisionSettings.mockResolvedValue({ kind: 'loaded', settings: CLOUD });

  await act(async () => radio(el, 'Your own endpoint').click());
  await type(
    el.querySelector<HTMLInputElement>('#decision-endpoint')!,
    'https://decide.example.com'
  );
  await act(async () => button(el, 'Save')!.click());

  await vi.waitFor(() =>
    expect(el.textContent).toContain(
      'Not saved — This server doesn’t let a workspace use its own endpoint. Auto-route uses the server’s model.'
    )
  );
  expect(el.querySelector('#decision-endpoint')).toBeNull();
  await shot(el, '06-endpoint-refused');
});

it('says the server chooses the model when it refuses a model choice', async () => {
  switchServers.updateDecisionSettings.mockResolvedValue({
    kind: 'refused',
    refusal: {
      code: 'backend_not_offered',
      message: 'The decision model is chosen by the server.',
    },
  });
  const el = await render(OWN_ENDPOINT);
  await vi.waitFor(() => expect(radios(el, 'Where decisions come from').length).toBe(2));

  await act(async () => radio(el, /^This server’s model/).click());
  await act(async () => button(el, 'Save')!.click());

  await vi.waitFor(() =>
    expect(el.textContent).toContain(
      'Not saved — This server chooses the model, so it can’t be changed here.'
    )
  );
});

it('says so when it cannot read message routing, rather than drawing a guess', async () => {
  switchServers.getDefaultRouting.mockResolvedValue({ kind: 'forbidden' });
  const el = await render({ kind: 'forbidden' });

  await vi.waitFor(() =>
    expect(el.textContent).toContain(
      'Only an admin of this workspace can view or change its message routing.'
    )
  );
});

it('leaves out what an older server has no route for', async () => {
  switchServers.getDefaultRouting.mockResolvedValue({ kind: 'unsupported' });
  const el = await render({ kind: 'unsupported' });

  await vi.waitFor(() =>
    expect(el.textContent).toContain('Auto-route isn’t available on this server.')
  );
  expect(el.textContent).not.toContain('Default routing for rooms');
});
