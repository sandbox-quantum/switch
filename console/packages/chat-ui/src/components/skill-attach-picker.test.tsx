import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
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
  it('stays closed on focus/click/ArrowDown when empty, opens on typing, portals outside the dialog shell, groups rows, and closes after a pick', () => {
    render(<Harness />);
    const input = screen.getByRole('combobox', { name: 'Add agents' });

    // Focusing, clicking, or pressing ArrowDown on an empty box keeps the list closed.
    fireEvent.focus(input);
    fireEvent.click(input);
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(screen.queryByRole('listbox')).toBeNull();

    // Typing the first character opens the floating list, portaled outside the dialog shell.
    fireEvent.change(input, { target: { value: 'c' } });
    const listbox = screen.getByRole('listbox', { name: 'Your agents' });
    expect(screen.getByTestId('dialog-shell').contains(listbox)).toBe(false);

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

    // ArrowDown skips from Release writer (index 0) to Scout (index 1); Enter picks Scout and closes the list.
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(screen.getByRole('status').textContent).toContain(
      "Scout won't use it until the agent controller on mac-mini is updated. It'll still be attached now."
    );

    // Typing again reopens the list; picking Ops adds it to the same grouped notice and closes the list.
    fireEvent.change(input, { target: { value: 'ops' } });
    fireEvent.click(screen.getByRole('option', { name: /Ops/ }));
    expect(screen.queryByRole('listbox')).toBeNull();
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
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('shows no-match only once typed, closes when cleared, and closes on Escape or blur', () => {
    render(<Harness />);
    const input = screen.getByRole('combobox', { name: 'Add agents' });
    fireEvent.focus(input);
    expect(screen.queryByRole('listbox')).toBeNull();

    fireEvent.change(input, { target: { value: 'zzzz-no-match' } });
    const listbox = screen.getByRole('listbox', { name: 'Your agents' });
    expect(screen.getByTestId('dialog-shell').contains(listbox)).toBe(false);
    expect(listbox.textContent).toContain('None of your agents matches');

    // Clearing the box closes the list.
    fireEvent.change(input, { target: { value: '' } });
    expect(screen.queryByRole('listbox')).toBeNull();

    // Typing again reopens it; Escape closes it; typing again and blurring closes it.
    fireEvent.change(input, { target: { value: 's' } });
    expect(screen.getByRole('listbox', { name: 'Your agents' })).toBeTruthy();
    fireEvent.keyDown(input, { key: 'Escape' });
    expect(screen.queryByRole('listbox')).toBeNull();

    fireEvent.change(input, { target: { value: 'sc' } });
    expect(screen.getByRole('listbox', { name: 'Your agents' })).toBeTruthy();
    fireEvent.blur(input);
    expect(screen.queryByRole('listbox')).toBeNull();
  });
});
