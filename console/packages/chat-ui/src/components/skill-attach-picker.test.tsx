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
  it('renders the dropdown inside the dialog shell, groups old-controller and blocked rows, and supports keyboard navigation', () => {
    render(<Harness />);
    const input = screen.getByRole('combobox', { name: 'Add agents' });

    fireEvent.focus(input);
    const listbox = screen.getByRole('listbox', { name: 'Your agents' });
    // Dropdown stays inside the dialog container rather than portaling to document.body.
    expect(screen.getByTestId('dialog-shell').contains(listbox)).toBe(true);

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

    // ArrowDown skips from Release writer (index 0) to Scout (index 1); Enter picks Scout.
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByRole('status').textContent).toContain(
      "Scout won't use it until the agent controller on mac-mini is updated. It'll still be attached now."
    );

    // Pick Ops on the same machine -> still one grouped notice, and dropdown stays open for the next pick.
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
    fireEvent.keyDown(input, { key: 'Escape' });
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('locks the results listbox height to the full-list height while typing', () => {
    const origRect = HTMLElement.prototype.getBoundingClientRect;
    HTMLElement.prototype.getBoundingClientRect = function () {
      if (this.getAttribute('role') === 'listbox') {
        return {
          height: 192,
          width: 320,
          top: 0,
          left: 0,
          bottom: 192,
          right: 320,
          x: 0,
          y: 0,
          toJSON: () => {},
        };
      }
      return origRect.call(this);
    };
    try {
      render(<Harness />);
      const input = screen.getByRole('combobox', { name: 'Add agents' });
      fireEvent.focus(input);
      const listbox = screen.getByRole('listbox', { name: 'Your agents' });
      expect(listbox.style.height).toBe('192px');

      fireEvent.change(input, { target: { value: 'zzzz-no-match' } });
      expect(listbox.textContent).toContain('None of your agents matches');
      expect(listbox.style.height).toBe('192px');
    } finally {
      HTMLElement.prototype.getBoundingClientRect = origRect;
    }
  });
});
