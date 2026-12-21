import type { RoomSkill, RoomSkillReach } from '@switch-console/switch-client/contracts/skills';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { RoomSkillsHost } from '../contracts/room-settings';
import type { RoomSkillChoice } from '../model/room-skills';
import { RoomSkillsSection } from './room-skills-section';

afterEach(cleanup);

const reach = (name: string, status: RoomSkillReach['status'], update = false): RoomSkillReach => ({
  agent_id: `id-${name}`,
  agent_name: name,
  status,
  device_needs_update: update,
});

function skill(overrides: Partial<RoomSkill>): RoomSkill {
  return {
    id: 'sk-1',
    name: 'postmortem',
    slug: 'postmortem',
    title: 'Postmortem',
    description: 'Write one up.',
    owner: { id: 'ada', name: 'Ada' },
    shared: true,
    only_owner_agents: false,
    has_scripts: false,
    attached_by: null,
    attached_at: '2026-12-01T00:00:00Z',
    can_detach: false,
    reach: [],
    ...overrides,
  };
}

function choice(overrides: Partial<RoomSkillChoice>): RoomSkillChoice {
  return {
    id: 'c-1',
    slug: 'triage',
    title: 'Triage',
    ownerName: 'Ada',
    mine: true,
    shared: true,
    hasScripts: false,
    kept: false,
    updatedAt: '2026-12-01T00:00:00Z',
    ...overrides,
  };
}

function setup(
  skills: RoomSkill[],
  host: Partial<RoomSkillsHost> = {},
  props: { canAttach?: boolean; viewerId?: string } = {}
) {
  const full: RoomSkillsHost = {
    list: vi.fn(() => Promise.resolve(skills)),
    attach: vi.fn(() => Promise.resolve(skills[0])),
    detach: vi.fn(() => Promise.resolve()),
    library: vi.fn(() => Promise.resolve([])),
    openSkill: vi.fn(),
    vocabulary: 'machine',
    ...host,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrap = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(
    <RoomSkillsSection
      scope="ws"
      roomId="r-1"
      roomName="incidents"
      canAttach={props.canAttach ?? true}
      archived={false}
      viewerId={props.viewerId ?? 'ada'}
      skills={full}
      describe={(cause, fallback) => (cause instanceof Error ? cause.message : fallback)}
    />,
    { wrapper: wrap }
  );
  return full;
}

describe('RoomSkillsSection', () => {
  it("says what the viewer's own agents got and only counts everyone else's", async () => {
    setup([
      skill({
        reach: [
          reach('Scout', 'sent'),
          reach('Ops helper', 'device_needs_update', true),
          reach('Grace bot', null, true),
          reach('Bob bot', null),
        ],
      }),
    ]);
    expect(
      await screen.findByText(
        'Sent to 1 of your 2 agents · Ops helper and Grace bot need a machine update · 2 other people’s agents · their owners see whether it was sent'
      )
    ).toBeInTheDocument();
  });

  it('marks a private skill as only your agents, with no line about anyone else', async () => {
    setup([
      skill({
        shared: false,
        only_owner_agents: true,
        reach: [reach('Scout', 'sent'), reach('Grace bot', null)],
      }),
    ]);
    const row = within((await screen.findByText('Postmortem')).closest('div')!.parentElement!);
    expect(row.getByText('Only your agents')).toBeInTheDocument();
    expect(screen.queryByText(/other person’s agent/)).toBeNull();
  });

  it('offers detach only where the server says the viewer may', async () => {
    const host = setup(
      [skill({ id: 'a', title: 'Mine', can_detach: true }), skill({ id: 'b', title: 'Theirs' })],
      {},
      { canAttach: false }
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Detach Mine' }));
    expect(screen.queryByRole('button', { name: 'Detach Theirs' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Attach skill/ })).toBeNull();
    expect(
      screen.getByText('Only the room owner and room admins can attach skills here.')
    ).toBeInTheDocument();
    await waitFor(() => expect(host.detach).toHaveBeenCalledWith('a'));
  });

  it('keeps what is left picked, and the dialog open, when one attach is refused', async () => {
    const attach = vi
      .fn()
      .mockResolvedValueOnce(skill({ id: 'c-1' }))
      .mockRejectedValueOnce(
        new Error('This room has 16 skills, the most it can have; remove one first.')
      );
    setup([skill({ name: 'postmortem' })], {
      attach,
      library: () =>
        Promise.resolve([
          choice({ id: 'c-1', title: 'Triage', slug: 'triage' }),
          choice({ id: 'c-2', title: 'Deploy', slug: 'deploy', hasScripts: true }),
          choice({ id: 'c-3', title: 'Other postmortem', slug: 'postmortem' }),
          choice({ id: 'c-4', title: 'Kept one', slug: 'kept', kept: true }),
        ]),
    });
    fireEvent.click(await screen.findByRole('button', { name: /Attach skill/ }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(
      await dialog.findByText('Same short name (postmortem) as a skill already in this room')
    ).toBeInTheDocument();
    expect(dialog.getByText("Kept copies can't be attached to rooms")).toBeInTheDocument();
    const boxes = dialog.getAllByRole('checkbox');
    expect(boxes).toHaveLength(2); // the blocked ones have none
    fireEvent.click(boxes[0]);
    fireEvent.click(boxes[1]);
    expect(
      dialog.getByText(
        'Includes scripts that agents in this room can run under their normal permission rules.'
      )
    ).toBeInTheDocument();
    fireEvent.click(dialog.getByRole('button', { name: 'Attach (2)' }));
    expect(
      await dialog.findByText('This room has 16 skills, the most it can have; remove one first.')
    ).toBeInTheDocument();
    expect(attach).toHaveBeenCalledTimes(2);
    expect(dialog.getByRole('button', { name: 'Attach (1)' })).toBeInTheDocument();
    expect(dialog.queryByText('Triage')).toBeNull(); // attached, so gone from the list
  });
});
