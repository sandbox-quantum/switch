import type { SkillRoom, SkillRoomCandidate } from '@switch-console/switch-client/contracts/skills';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ParticipantMarks } from './participant-picker';
import { SkillAgentsPanel } from './skill-page-layout';
import { type SkillRoomsHost, type SkillRoomsSkill, useSkillRoomsTab } from './skill-rooms-tab';

afterEach(cleanup);

const marks: ParticipantMarks = {
  AgentAvatar: () => <span />,
  useAgentAccent: () => null,
};

const room = (overrides: Partial<SkillRoom>): SkillRoom => ({
  id: 'r-1',
  name: 'incidents',
  bridge: 'Slack',
  agents_count: 3,
  can_detach: false,
  needs_update: false,
  ...overrides,
});

const candidate = (overrides: Partial<SkillRoomCandidate>): SkillRoomCandidate => ({
  id: 'r-9',
  name: 'ops',
  bridge: null,
  already_attached: false,
  has_same_slug: false,
  at_skill_limit: false,
  ...overrides,
});

const SKILL: SkillRoomsSkill = {
  id: 'sk-1',
  title: 'Postmortem',
  slug: 'postmortem',
  shared: true,
  hasScripts: false,
};

function Page({
  rooms,
  host,
  skill,
  enabled = true,
}: {
  rooms: SkillRoom[] | undefined;
  host: SkillRoomsHost;
  skill: SkillRoomsSkill;
  enabled?: boolean;
}) {
  const roomsTab = useSkillRoomsTab({
    skill,
    rooms,
    host,
    vocabulary: 'machine',
    enabled,
    onChanged: () => {},
  });
  return (
    <SkillAgentsPanel
      agents={[]}
      canAttach
      onOpenAttach={() => {}}
      emptyText="None of your agents have this skill yet."
      serverId={null}
      vocabulary="machine"
      marks={marks}
      roomsTab={roomsTab}
    />
  );
}

function setup(
  rooms: SkillRoom[] | undefined,
  candidates: SkillRoomCandidate[],
  overrides: Partial<SkillRoomsHost> = {},
  skill: SkillRoomsSkill = SKILL,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
) {
  const host: SkillRoomsHost = {
    scope: 'ws',
    candidates: vi.fn(() => Promise.resolve(candidates)),
    attach: vi.fn(() => Promise.resolve()),
    detach: vi.fn(() => Promise.resolve()),
    openRoom: vi.fn(),
    describe: (cause, fallback) => (cause instanceof Error ? cause.message : fallback),
    ...overrides,
  };
  render(
    <QueryClientProvider client={client}>
      <Page rooms={rooms} host={host} skill={skill} />
    </QueryClientProvider>
  );
  return host;
}

describe('the skill page’s Rooms tab', () => {
  it('keeps the single agents card for a server without skills on rooms', () => {
    setup(undefined, []);
    expect(screen.getByRole('heading', { name: 'Agents with this skill' })).toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: /Rooms/ })).toBeNull();
  });

  it('lists the rooms, flags an old device without naming the agent, and removes where allowed', async () => {
    const host = setup(
      [
        room({ id: 'r-1', name: 'incidents', can_detach: true, needs_update: true }),
        room({ id: 'r-2', name: 'graces-room', bridge: null, agents_count: 1 }),
      ],
      [candidate({ id: 'r-1', already_attached: true })]
    );
    expect(screen.getByRole('heading', { name: 'Attached to' })).toBeInTheDocument();
    fireEvent.click(screen.getByText('Rooms (2)'));
    expect(screen.getByText('Slack · 3 agents')).toBeInTheDocument();
    expect(screen.getByText('1 agent')).toBeInTheDocument();
    expect(
      screen.getByText(
        'An agent in #incidents needs a machine update before it can use room skills.'
      )
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Remove from #graces-room' })).toBeNull();
    // Every room the viewer could attach to has it already: no Attach.
    await waitFor(() => expect(host.candidates).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: /Attach/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Remove from #incidents' }));
    await waitFor(() => expect(host.detach).toHaveBeenCalledWith('r-1'));
    fireEvent.click(screen.getByRole('button', { name: '#graces-room' }));
    expect(host.openRoom).toHaveBeenCalledWith('r-2');
  });

  it('shows no Rooms tab for a skill that can never go on a room', () => {
    // A kept copy, or one hidden while sharing is off: the server lists no rooms.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const host: SkillRoomsHost = {
      scope: 'ws',
      candidates: vi.fn(() => Promise.resolve([])),
      attach: vi.fn(() => Promise.resolve()),
      detach: vi.fn(() => Promise.resolve()),
      openRoom: vi.fn(),
      describe: (_cause, fallback) => fallback,
    };
    render(
      <QueryClientProvider client={client}>
        <Page rooms={[]} host={host} skill={SKILL} enabled={false} />
      </QueryClientProvider>
    );
    expect(screen.queryByText(/Rooms \(/)).toBeNull();
    expect(screen.getByRole('heading', { name: 'Agents with this skill' })).toBeInTheDocument();
  });

  it('starts each skill’s Rooms tab afresh, whatever was left on the last one', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let failDetach: (cause: Error) => void = () => {};
    const host: SkillRoomsHost = {
      scope: 'ws',
      candidates: vi.fn(() => Promise.resolve([])),
      attach: vi.fn(() => Promise.resolve()),
      detach: vi.fn(
        () =>
          new Promise<void>((_resolve, reject) => {
            failDetach = reject;
          })
      ),
      openRoom: vi.fn(),
      describe: (cause, fallback) => (cause instanceof Error ? cause.message : fallback),
    };
    const rooms = [room({ can_detach: true })];
    const view = (skill: SkillRoomsSkill) => (
      <QueryClientProvider client={client}>
        <Page rooms={rooms} host={host} skill={skill} />
      </QueryClientProvider>
    );
    const { rerender } = render(view(SKILL));
    fireEvent.click(screen.getByText('Rooms (1)'));
    fireEvent.click(screen.getByRole('button', { name: 'Remove from #incidents' }));
    failDetach(new Error('Switch refused the first removal.'));
    expect(await screen.findByText('Switch refused the first removal.')).toBeInTheDocument();
    // Another skill's page, the component kept (the web dashboard's route).
    rerender(view({ ...SKILL, id: 'sk-2', title: 'Runbook' }));
    expect(screen.queryByText('Switch refused the first removal.')).toBeNull();
    // A removal still under way for the first skill says nothing on the second.
    fireEvent.click(screen.getByRole('button', { name: 'Remove from #incidents' }));
    rerender(view({ ...SKILL, id: 'sk-3', title: 'Triage' }));
    failDetach(new Error('Late answer for sk-2.'));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByText('Late answer for sk-2.')).toBeNull();
    expect(screen.getByRole('button', { name: 'Remove from #incidents' })).toBeEnabled();
  });

  it('says a private skill reaches only your agents there', () => {
    setup([room({})], [], {}, { ...SKILL, shared: false });
    fireEvent.click(screen.getByText('Rooms (1)'));
    expect(
      screen.getByText('Private skill — sent only to your own agents in these rooms.')
    ).toBeInTheDocument();
  });

  it('attaches to the rooms picked, with why the others can’t take it', async () => {
    const host = setup(
      [],
      [
        candidate({ id: 'r-a', name: 'ops' }),
        candidate({ id: 'r-b', name: 'full', at_skill_limit: true }),
        candidate({ id: 'r-c', name: 'clash', has_same_slug: true }),
      ]
    );
    fireEvent.click(screen.getByText('Rooms (0)'));
    expect(screen.getByText('No rooms have this skill yet.')).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: /Attach to rooms/ }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('Attach “Postmortem” to rooms')).toBeInTheDocument();
    expect(dialog.getByText('Room already has 16 skills (maximum)')).toBeInTheDocument();
    expect(dialog.getByText('Room already has a skill named postmortem')).toBeInTheDocument();
    const boxes = dialog.getAllByRole('checkbox');
    expect(boxes).toHaveLength(1);
    fireEvent.click(boxes[0]);
    fireEvent.click(dialog.getByRole('button', { name: 'Attach (1)' }));
    await waitFor(() => expect(host.attach).toHaveBeenCalledWith('r-a'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('never keeps picked a room the skill can no longer go on', async () => {
    let attached = false;
    const host = setup([], [], {
      candidates: vi.fn(() =>
        Promise.resolve(
          attached
            ? [
                candidate({ id: 'r-a', name: 'ops', already_attached: true }),
                candidate({ id: 'r-b', name: 'other', at_skill_limit: true }),
              ]
            : [candidate({ id: 'r-a', name: 'ops' }), candidate({ id: 'r-b', name: 'other' })]
        )
      ),
      attach: vi
        .fn()
        .mockImplementationOnce(() => {
          // The other room fills up meanwhile.
          attached = true;
          return Promise.resolve();
        })
        .mockRejectedValueOnce(new Error('This room has 16 skills, the most it can have.')),
    });
    fireEvent.click(screen.getByText('Rooms (0)'));
    fireEvent.click(await screen.findByRole('button', { name: /Attach to rooms/ }));
    const dialog = within(await screen.findByRole('dialog'));
    for (const box of dialog.getAllByRole('checkbox')) fireEvent.click(box);
    fireEvent.click(dialog.getByRole('button', { name: 'Attach (2)' }));
    expect(
      await dialog.findByText('This room has 16 skills, the most it can have.')
    ).toBeInTheDocument();
    expect(host.attach).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(dialog.getByRole('button', { name: 'Attach' })).toBeDisabled());
  });

  it('asks again which rooms it can go on once its short name changes', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const candidates = vi.fn(() => Promise.resolve([candidate({})]));
    const host: SkillRoomsHost = {
      scope: 'ws',
      candidates,
      attach: vi.fn(() => Promise.resolve()),
      detach: vi.fn(() => Promise.resolve()),
      openRoom: vi.fn(),
      describe: (_cause, fallback) => fallback,
    };
    const view = (skill: SkillRoomsSkill) => (
      <QueryClientProvider client={client}>
        <Page rooms={[]} host={host} skill={skill} />
      </QueryClientProvider>
    );
    const { rerender } = render(view(SKILL));
    await waitFor(() => expect(candidates).toHaveBeenCalledTimes(1));
    // A room's "same short name" depends on the slug: renamed, it is read again.
    rerender(view({ ...SKILL, slug: 'post-incident' }));
    await waitFor(() => expect(candidates).toHaveBeenCalledTimes(2));
  });

  it('says when the rooms it could go on can’t be loaded, and tries again', async () => {
    const candidates = vi
      .fn()
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValueOnce([candidate({})]);
    setup([room({})], [], { candidates });
    fireEvent.click(screen.getByText('Rooms (1)'));
    expect(await screen.findByText('down')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Attach/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: /Attach/ })).toBeInTheDocument();
  });

  it('says at once when the rooms can’t be loaded the first time, whatever the app retries', async () => {
    const candidates = vi.fn().mockRejectedValue(new Error('down'));
    // The app's own client, which retries a failed read.
    setup([], [], { candidates }, SKILL, new QueryClient());
    fireEvent.click(screen.getByText('Rooms (0)'));
    expect(await screen.findByText('down')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(candidates).toHaveBeenCalledTimes(1);
  });
});
