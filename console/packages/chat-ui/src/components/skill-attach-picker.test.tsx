import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SkillAttachCandidate } from '../model/skill-attach-picker';
import type { ParticipantMarks } from './participant-picker';
import { SkillAttachPicker } from './skill-attach-picker';

const TEST_MARKS: ParticipantMarks = {
  AgentAvatar: ({ name }) => <span data-testid="avatar">{name.slice(0, 1)}</span>,
  useAgentAccent: () => null,
};

const CANDIDATES: SkillAttachCandidate[] = [
  {
    id: 'writer',
    name: 'Release writer',
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'simon-laptop',
    placeKind: 'console',
    oldController: false,
    blockReason: null,
  },
  {
    id: 'scout',
    name: 'Scout',
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: true,
    blockReason: null,
  },
  {
    id: 'ops',
    name: 'Ops',
    iconUrl: null,
    provider: 'Codex',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: true,
    blockReason: null,
  },
  {
    id: 'docs',
    name: 'Docs helper',
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'build-box',
    placeKind: 'controller',
    oldController: false,
    blockReason: 'Already attached',
  },
];

function Harness({ vocabulary = 'machine' }: { vocabulary?: 'machine' | 'device' }) {
  const [pickedIds, setPickedIds] = useState<string[]>([]);
  return (
    <div data-testid="dialog-shell">
      <SkillAttachPicker
        candidates={CANDIDATES}
        pickedIds={pickedIds}
        onChange={setPickedIds}
        serverId="srv"
        inputId="attach-test"
        loading={false}
        busy={false}
        vocabulary={vocabulary}
        marks={TEST_MARKS}
      />
    </div>
  );
}

afterEach(cleanup);

describe('SkillAttachPicker', () => {
  it('shows the inline max-h-60 list on open without typing, keeps it inside the dialog shell, groups rows, and stays open after a pick', () => {
    render(<Harness />);
    const input = screen.getByRole('combobox', { name: 'Add agents' });

    // List is visible immediately on open with no typing or focus, inside the dialog shell, capped with max-h-60 (not fixed h-60).
    const listbox = screen.getByRole('listbox', { name: 'Your agents' });
    expect(screen.getByTestId('dialog-shell').contains(listbox)).toBe(true);
    expect(listbox.classList.contains('max-h-60')).toBe(true);
    expect(listbox.classList.contains('h-60')).toBe(false);
    expect(listbox.style.height).toBe('');

    expect(listbox.textContent).toContain(
      'Needs an update before it can use skills · you can still attach'
    );
    expect(listbox.textContent).toContain("Can't attach");
    const blocked = screen.getByRole('option', { name: /Docs helper/ });
    expect(blocked.getAttribute('aria-disabled')).toBe('true');
    expect(blocked.textContent).toContain('Already attached');
    expect(screen.getByTitle('Already attached')).toBeTruthy();

    // No notice until an old-controller agent is picked.
    expect(screen.queryByRole('status')).toBeNull();

    // ArrowDown skips from Release writer (index 0) to Scout (index 1); Enter picks Scout and keeps the list open.
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByRole('listbox', { name: 'Your agents' })).toBeTruthy();
    expect(screen.getByRole('status').textContent).toContain(
      "Scout won't use it until the agent controller on mac-mini is updated. It'll still be attached now."
    );

    // Pick Ops on the same machine -> still one grouped notice, and list stays open.
    fireEvent.click(screen.getByRole('option', { name: /Ops/ }));
    expect(screen.getByRole('listbox', { name: 'Your agents' })).toBeTruthy();
    expect(screen.getByRole('status').textContent).toContain(
      "Scout and Ops won't use it until the agent controller on mac-mini is updated. They'll still be attached now."
    );

    // Backspace on empty query removes Ops; clicking ✕ on Scout restores focus to the input.
    fireEvent.keyDown(input, { key: 'Backspace' });
    expect(screen.getByRole('status').textContent).toContain("Scout won't use it");
    const removeScout = screen.getByRole('button', { name: 'Remove Scout' });
    removeScout.focus();
    expect(document.activeElement).toBe(removeScout);
    fireEvent.click(removeScout);
    expect(document.activeElement).toBe(input);
    expect(screen.getByRole('listbox', { name: 'Your agents' })).toBeTruthy();
  });

  it('caps the inline list with max-h-60 (not fixed h-60), shows single-line empty states, and lets Escape bubble without collapsing the list', () => {
    const pickableOnly: SkillAttachCandidate[] = [CANDIDATES[0], CANDIDATES[1]];
    const { rerender } = render(
      <SkillAttachPicker
        candidates={pickableOnly}
        pickedIds={[]}
        onChange={() => {}}
        serverId="srv"
        inputId="attach-3"
        loading={false}
        busy={false}
        vocabulary="machine"
        marks={TEST_MARKS}
      />
    );
    const listbox = screen.getByRole('listbox', { name: 'Your agents' });
    expect(listbox.classList.contains('max-h-60')).toBe(true);
    expect(listbox.classList.contains('h-60')).toBe(false);
    expect(listbox.style.height).toBe('');
    expect(screen.getAllByRole('option')).toHaveLength(2);

    const input = screen.getByRole('combobox', { name: 'Add agents' });
    fireEvent.change(input, { target: { value: 'zzzz-no-match' } });
    expect(listbox.textContent).toContain('None of your agents matches');
    expect(listbox.classList.contains('max-h-60')).toBe(true);
    expect(listbox.classList.contains('h-60')).toBe(false);

    // Clearing and picking every agent leaves one short line inside the max-h-60 list.
    fireEvent.change(input, { target: { value: '' } });
    rerender(
      <SkillAttachPicker
        candidates={pickableOnly}
        pickedIds={['writer', 'scout']}
        onChange={() => {}}
        serverId="srv"
        inputId="attach-3"
        loading={false}
        busy={false}
        vocabulary="machine"
        marks={TEST_MARKS}
      />
    );
    expect(listbox.textContent).toBe('All your agents are picked.');
    expect(listbox.classList.contains('max-h-60')).toBe(true);
    expect(listbox.classList.contains('h-60')).toBe(false);

    // Escape does not collapse the list and is not swallowed, so the dialog closes on the first press.
    const notPrevented = fireEvent.keyDown(input, { key: 'Escape' });
    expect(notPrevented).toBe(true);
    expect(screen.getByRole('listbox', { name: 'Your agents' })).toBeTruthy();
  });

  it('shows empty-agents copy when candidates is empty, leaves listbox mousedown unprevented for scrollbars, and disables pickable rows when disabled', () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <SkillAttachPicker
        candidates={[]}
        pickedIds={[]}
        onChange={onChange}
        serverId="srv"
        inputId="attach-empty"
        loading={false}
        busy={false}
        vocabulary="machine"
        marks={TEST_MARKS}
      />
    );
    const emptyListbox = screen.getByRole('listbox', { name: 'Your agents' });
    expect(emptyListbox.textContent).toBe("You don't have any agents yet.");

    // Mousedown on the listbox scroll container itself must not be prevented (so scrollbar dragging works).
    const listMouseDown = new MouseEvent('mousedown', { bubbles: true, cancelable: true });
    emptyListbox.dispatchEvent(listMouseDown);
    expect(listMouseDown.defaultPrevented).toBe(false);

    // When disabled=true, pickable rows expose aria-disabled, drop active highlight/cursor-wait, and ignore clicks.
    const candidates: SkillAttachCandidate[] = [
      {
        id: 'writer',
        name: 'Release writer',
        provider: 'Claude Code',
        placeName: 'build-box',
        placeKind: 'controller',
        iconUrl: null,
        oldController: false,
        loading: false,
        blockReason: null,
      },
      {
        id: 'scout',
        name: 'Scout',
        provider: 'Codex',
        placeName: 'mac-mini',
        placeKind: 'controller',
        iconUrl: null,
        oldController: false,
        loading: false,
        blockReason: null,
      },
    ];
    rerender(
      <SkillAttachPicker
        candidates={candidates}
        pickedIds={[]}
        onChange={onChange}
        serverId="srv"
        inputId="attach-empty"
        loading={false}
        disabled
        busy={false}
        vocabulary="machine"
        marks={TEST_MARKS}
      />
    );
    const [firstRow, secondRow] = screen.getAllByRole('option');
    expect(firstRow.getAttribute('aria-disabled')).toBe('true');
    expect(firstRow.getAttribute('aria-selected')).toBe('false');
    expect(firstRow.className).toContain('aria-disabled:cursor-default');
    expect(firstRow.className).not.toContain('aria-disabled:cursor-wait');
    fireEvent.mouseEnter(secondRow);
    expect(secondRow.getAttribute('aria-selected')).toBe('false');
    fireEvent.click(firstRow);
    expect(onChange).not.toHaveBeenCalled();

    // Option rows still preventDefault on mousedown so clicking an option keeps focus in the input.
    const rowMouseDown = new MouseEvent('mousedown', { bubbles: true, cancelable: true });
    firstRow.dispatchEvent(rowMouseDown);
    expect(rowMouseDown.defaultPrevented).toBe(true);
  });
});
