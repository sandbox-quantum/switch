import type { Participant } from '@switch-console/chat-ui/model/participant-search';
/**
 * With the participant suggestions open, a real click on a button below them
 * does what it says the first time: the list closing must not move the button
 * out from under the pointer before the click lands.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { userEvent } from 'vitest/browser';
import { ParticipantPicker } from '@renderer/lib/components/participant-picker';

let container: HTMLDivElement | null = null;
let root: Root | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

const candidates: Participant[] = Array.from({ length: 6 }, (_, i) => ({
  kind: 'agent',
  id: `a${i}`,
  name: `helper-${i}`,
  iconUrl: null,
  detail: 'Agent · Claude Code',
}));

it.each(['Cancel', 'Create'])(
  'runs %s on the first click while the suggestions are open, once',
  async (label) => {
    const onCancel = vi.fn();
    const onCreate = vi.fn();
    container = document.createElement('div');
    container.style.width = '400px';
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () =>
      root!.render(
        <QueryClientProvider client={new QueryClient()}>
          <ParticipantPicker
            candidates={candidates}
            picked={[]}
            onChange={() => {}}
            serverId={null}
            loading={false}
            inputId="participants"
            autoFocus={false}
            busy={false}
            // As in the New room dialog: the list pushes the buttons down.
          />
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
          <button type="button" onClick={onCreate}>
            Create
          </button>
        </QueryClientProvider>
      )
    );
    const input = container.querySelector('input')!;
    await userEvent.click(input);
    await userEvent.type(input, 'helper');
    expect(document.querySelector('[role="listbox"]')).not.toBeNull();

    const button = [...container.querySelectorAll('button')].find((b) => b.textContent === label)!;
    await userEvent.click(button);
    await act(async () => await new Promise((resolve) => setTimeout(resolve, 20)));

    expect((label === 'Cancel' ? onCancel : onCreate).mock.calls).toHaveLength(1);
    expect((label === 'Cancel' ? onCreate : onCancel).mock.calls).toHaveLength(0);
    expect(document.querySelector('[role="listbox"]')).toBeNull();
  }
);

it('closes the suggestions when focus moves away programmatically (not via click or Tab)', async () => {
  container = document.createElement('div');
  container.style.width = '400px';
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={new QueryClient()}>
        <ParticipantPicker
          candidates={candidates}
          picked={[]}
          onChange={() => {}}
          serverId={null}
          loading={false}
          inputId="participants"
          autoFocus={false}
          busy={false}
        />
        <button type="button">Other</button>
      </QueryClientProvider>
    )
  );
  const input = container.querySelector('input')!;
  await userEvent.click(input);
  expect(document.querySelector('[role="listbox"]')).not.toBeNull();

  const other = container.querySelector('button')!;
  await act(async () => {
    other.focus();
  });
  expect(document.activeElement).toBe(other);
  await expect.poll(() => document.querySelector('[role="listbox"]')).toBeNull();
});

it('restores focus to the input when removing a picked chip', async () => {
  container = document.createElement('div');
  container.style.width = '400px';
  document.body.appendChild(container);
  root = createRoot(container);
  const picked = [candidates[0]];
  const onChange = vi.fn();
  await act(async () =>
    root!.render(
      <QueryClientProvider client={new QueryClient()}>
        <ParticipantPicker
          candidates={candidates}
          picked={picked}
          onChange={onChange}
          serverId={null}
          loading={false}
          inputId="participants"
          autoFocus={false}
          busy={false}
        />
      </QueryClientProvider>
    )
  );
  const input = container.querySelector('input')!;
  const removeBtn = container.querySelector<HTMLButtonElement>(
    `button[aria-label="Remove ${candidates[0].name}"]`
  )!;
  await userEvent.click(removeBtn);
  expect(onChange).toHaveBeenCalledWith([]);
  expect(document.activeElement).toBe(input);
});
