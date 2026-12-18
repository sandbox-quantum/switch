import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { SkillPanelAgent } from '../model/skill-page';
import type { ParticipantMarks } from './participant-picker';
import { SkillAgentsPanel, SkillPageHeader, SkillPageShell } from './skill-page-layout';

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
});
