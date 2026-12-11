/**
 * The add-server chooser's Switch Cloud choice: listed last; offered by a build
 * told where the Cloud is until it has been added, coming soon and disabled in
 * one that names none, and unavailable, saying why, when the build's Cloud
 * configuration could not be read.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchCloudAvailability } from '@renderer/features/switch-servers/switch-cloud-store';

const connectToSwitchCloud = vi.hoisted(() => vi.fn());
const cloud = vi.hoisted(() => ({
  current: { kind: 'closed' } as SwitchCloudAvailability,
}));
const servers = vi.hoisted(() => ({ list: [] as { id: string; url: string }[] }));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/features/switch-servers/use-switch-cloud', () => ({
  useSwitchCloud: () => cloud.current,
}));

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: {
    get servers() {
      return servers.list;
    },
    connectToSwitchCloud,
  },
}));

import { ChooseStep } from '@renderer/features/switch-servers/AddServerModal';
import { WizardChromeProvider } from '@renderer/lib/ui/wizard-frame';

let container: HTMLDivElement | null = null;
let root: Root | null = null;
const onCloud = vi.fn();

beforeEach(() => {
  cloud.current = { kind: 'closed' };
  servers.list = [];
  connectToSwitchCloud.mockReset();
  onCloud.mockReset();
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLDivElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const noop = () => {};
  await act(async () =>
    root!.render(
      // Drawn as a page, the way first run draws it, so it needs no dialog.
      <WizardChromeProvider chrome="page" exit={null}>
        <ChooseStep
          onLocal={noop}
          onRemoteHost={noop}
          onExternal={noop}
          onCloud={onCloud}
          onClose={noop}
        />
      </WizardChromeProvider>
    )
  );
  return container;
}

/** The chooser's cards, in the order they are drawn: every button but Cancel. */
function cards(el: HTMLElement): HTMLButtonElement[] {
  return [...el.querySelectorAll<HTMLButtonElement>('button')].filter(
    (b) => b.textContent?.trim() !== 'Cancel'
  );
}

describe('the Switch Cloud choice in a build that names no Cloud', () => {
  it('is listed last, as coming soon and disabled', async () => {
    const el = await render();

    const all = cards(el);
    expect(all.map((b) => b.textContent)).toEqual([
      expect.stringContaining('Run a server on this computer'),
      expect.stringContaining('Run or join a server on a remote host'),
      expect.stringContaining('Connect to an existing server'),
      expect.stringContaining('Switch Cloud'),
    ]);
    const card = all.at(-1)!;
    expect(card.textContent).toContain('Coming soon');
    expect(card.disabled).toBe(true);
    expect(card.getAttribute('aria-disabled')).toBe('true');
  });

  it('cannot be clicked or focused, and never connects', async () => {
    const el = await render();
    const card = cards(el).at(-1)!;

    await act(async () => card.click());
    card.focus();

    expect(document.activeElement).not.toBe(card);
    expect(connectToSwitchCloud).not.toHaveBeenCalled();
  });

  it('leaves the other choices choosable', async () => {
    const el = await render();
    for (const card of cards(el).slice(0, -1)) expect(card.disabled).toBe(false);
  });
});

describe('the Switch Cloud choice in a build told where the Cloud is', () => {
  beforeEach(() => {
    cloud.current = { kind: 'open', url: 'https://cloud.example.invalid' };
  });

  it('is offered last, naming where the Cloud is', async () => {
    const el = await render();

    const card = cards(el).at(-1)!;
    expect(card.textContent).toContain('Connect to Switch Cloud');
    expect(card.textContent).toContain('cloud.example.invalid');
    expect(card.textContent).not.toContain('Coming soon');
    expect(card.disabled).toBe(false);
  });

  it('registers the Cloud and hands the server on', async () => {
    const server = { id: 'cloud-1', url: 'https://cloud.example.invalid' };
    connectToSwitchCloud.mockResolvedValue(server);
    const el = await render();

    await act(async () => cards(el).at(-1)!.click());

    expect(connectToSwitchCloud).toHaveBeenCalledOnce();
    expect(onCloud).toHaveBeenCalledWith(server);
  });

  it('says why when the Cloud cannot be registered, and lets the person try again', async () => {
    connectToSwitchCloud.mockRejectedValue(new Error('The server did not answer.'));
    const el = await render();

    await act(async () => cards(el).at(-1)!.click());

    expect(onCloud).not.toHaveBeenCalled();
    expect(el.textContent).toContain('Could not connect to Switch Cloud');
    expect(el.textContent).toContain('The server did not answer.');
    for (const card of cards(el)) expect(card.disabled).toBe(false);
  });

  it('is not offered again once the Cloud has been added', async () => {
    servers.list = [{ id: 'cloud-1', url: 'https://cloud.example.invalid' }];
    const el = await render();

    expect(cards(el).some((b) => b.textContent?.includes('Switch Cloud'))).toBe(false);
  });
});

describe('the Switch Cloud choice when the build cannot read its Cloud configuration', () => {
  it('is unavailable, and says why', async () => {
    cloud.current = {
      kind: 'failed',
      headline: 'Could not read the Switch Cloud configuration.',
      detail: 'SWITCH_CLOUD_URL is not a URL: nope',
    };
    const el = await render();

    const card = cards(el).at(-1)!;
    expect(card.textContent).toContain('Unavailable');
    expect(card.disabled).toBe(true);
    expect(el.textContent).toContain('SWITCH_CLOUD_URL is not a URL: nope');
  });
});
