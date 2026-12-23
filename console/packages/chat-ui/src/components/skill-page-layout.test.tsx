import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SkillPanelAgent } from '../model/skill-page';
import type { ParticipantMarks } from './participant-picker';
import {
  SkillAgentsPanel,
  SkillPageHeader,
  SkillPageShell,
  SkillSaveBar,
} from './skill-page-layout';

const TEST_MARKS: ParticipantMarks = {
  AgentAvatar: ({ name }) => <span data-testid="avatar">{name.slice(0, 1)}</span>,
  useAgentAccent: () => null,
};

const AGENTS: SkillPanelAgent[] = [
  {
    id: 'a1',
    name: 'Release writer',
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'build-box',
    placeKind: 'controller',
    oldController: false,
  },
  {
    id: 'a2',
    name: 'Scout',
    iconUrl: null,
    provider: 'Claude Code',
    placeName: 'mac-mini',
    placeKind: 'controller',
    oldController: true,
  },
];

afterEach(cleanup);

describe('SkillPageHeader and SkillAgentsPanel', () => {
  it('renders the jump link for 0 and N agents and calls onJumpToAgents when clicked', () => {
    const onJump = vi.fn();
    const { rerender } = render(
      <SkillPageShell
        header={
          <SkillPageHeader
            onBack={vi.fn()}
            title="PR review"
            slug="pr-review"
            meta={<span>Owned by you</span>}
            attachedCount={0}
            onJumpToAgents={onJump}
          />
        }
        details={<div>Details</div>}
        panel={
          <SkillAgentsPanel
            agents={[]}
            canAttach
            onOpenAttach={vi.fn()}
            emptyText="None of your agents have this skill yet."
            serverId="srv"
            vocabulary="machine"
            marks={TEST_MARKS}
          />
        }
      />
    );

    const zeroJump = screen.getByRole('button', { name: 'Not in any of your agents ↓' });
    fireEvent.click(zeroJump);
    expect(onJump).toHaveBeenCalledTimes(1);

    rerender(
      <SkillPageShell
        header={
          <SkillPageHeader
            onBack={vi.fn()}
            title="PR review"
            slug="pr-review"
            meta={<span>Owned by you</span>}
            attachedCount={2}
            onJumpToAgents={onJump}
          />
        }
        details={<div>Details</div>}
        panel={
          <SkillAgentsPanel
            agents={AGENTS}
            canAttach
            onOpenAttach={vi.fn()}
            onRemoveAgent={vi.fn()}
            emptyText="None of your agents have this skill yet."
            serverId="srv"
            vocabulary="machine"
            marks={TEST_MARKS}
          />
        }
      />
    );

    expect(screen.getByRole('button', { name: 'In 2 of your agents ↓' })).toBeTruthy();
    expect(screen.getByRole('status').textContent).toContain(
      'Scout gets it once the agent controller on mac-mini is updated.'
    );
  });

  it('calls onRemoveAgent when clicking ✕ on an agent row', () => {
    const onRemove = vi.fn();
    render(
      <SkillAgentsPanel
        agents={AGENTS}
        canAttach
        onOpenAttach={vi.fn()}
        onRemoveAgent={onRemove}
        emptyText="None."
        serverId="srv"
        vocabulary="device"
        marks={TEST_MARKS}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: 'Remove from Scout' }));
    expect(onRemove).toHaveBeenCalledWith(AGENTS[1]);
  });

  it('shows SkillSaveBar only when dirty, handles saving/error/saved states, and calls Discard', () => {
    const onDiscard = vi.fn();
    const { rerender } = render(
      <SkillSaveBar dirty={false} saving={false} saved={false} canSave onDiscard={onDiscard} />
    );
    expect(screen.queryByRole('button', { name: 'Save changes' })).toBeNull();
    expect(screen.queryByText('All changes saved')).toBeNull();

    rerender(<SkillSaveBar dirty saving={false} saved={false} canSave onDiscard={onDiscard} />);
    expect(screen.getByText('Unsaved changes')).toBeTruthy();
    expect(screen.getByText('Agents keep the saved version until you save.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(onDiscard).toHaveBeenCalledTimes(1);

    rerender(<SkillSaveBar dirty saving saved={false} canSave onDiscard={onDiscard} />);
    expect(screen.getByText('Saving changes…')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Saving…' }) as HTMLButtonElement).disabled).toBe(
      true
    );
    expect((screen.getByRole('button', { name: 'Discard' }) as HTMLButtonElement).disabled).toBe(
      true
    );

    rerender(
      <SkillSaveBar
        dirty
        saving={false}
        saved={false}
        canSave
        error="Could not save skill."
        onDiscard={onDiscard}
      />
    );
    expect(screen.getByRole('alert').textContent).toContain('Could not save skill.');

    rerender(
      <SkillSaveBar
        dirty
        saving={false}
        saved={false}
        canSave={false}
        disabledReason="Short name is required."
        onDiscard={onDiscard}
      />
    );
    expect(screen.getByText('Short name is required.')).toBeTruthy();
    expect(
      (screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled
    ).toBe(true);

    rerender(<SkillSaveBar dirty={false} saving={false} saved canSave onDiscard={onDiscard} />);
    expect(screen.queryByRole('button', { name: 'Save changes' })).toBeNull();
    expect(screen.getByRole('status').textContent).toContain('All changes saved');
  });
});
