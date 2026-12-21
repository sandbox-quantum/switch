import type {
  RoomRouting,
  RoomRoutingChange,
} from '@switch-console/switch-client/contracts/room-settings';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { RoomSettingsHost } from '../contracts/room-settings';
import { RoomRoutingSection } from './room-routing-section';

const AGENTS = [
  { id: 'agent-helper', name: 'helper' },
  { id: 'agent-reviewer', name: 'reviewer' },
];

const FOLLOWS_DEFAULT: RoomRouting = {
  mode: 'follow_ups',
  agent: null,
  source: 'workspace_default',
  fallbackAgent: null,
  autoRouteAvailable: true,
  autoRouteReason: null,
};

type Host = Pick<RoomSettingsHost, 'setRouting' | 'setTriageAgent' | 'describe'>;

function hostWith(changes: Partial<Host> = {}): Host {
  return {
    setRouting: vi.fn(async () => {}),
    setTriageAgent: vi.fn(async () => {}),
    describe: (cause, fallback) => (cause instanceof Error ? cause.message : fallback),
    ...changes,
  };
}

/** The control as an app holds it: what the server answers becomes what it shows. */
function Saving({
  initial,
  answer,
  host,
}: {
  initial: RoomRouting;
  answer: (change: RoomRoutingChange) => Partial<RoomRouting>;
  host: Host;
}) {
  const [routing, setRouting] = useState(initial);
  return (
    <RoomRoutingSection
      routing={routing}
      agents={AGENTS}
      canWrite
      canChooseTriage
      host={{
        ...host,
        setRouting: async (change) => {
          await host.setRouting(change);
          setRouting((current) => ({ ...current, ...answer(change) }));
        },
      }}
    />
  );
}

function radio(name: string): HTMLElement {
  return screen.getByRole('radio', { name });
}

describe('RoomRoutingSection', () => {
  afterEach(cleanup);

  it('shows a room following the workspace default, and what that comes to', () => {
    render(
      <RoomRoutingSection
        routing={FOLLOWS_DEFAULT}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={hostWith()}
      />
    );
    expect(screen.getByText('Follow-ups. This room follows the workspace default.')).toBeTruthy();
    expect(radio('Workspace default (currently Follow-ups)').getAttribute('aria-checked')).toBe(
      'true'
    );
    for (const mode of ['Auto-route', 'Follow-ups', 'Mentions only', 'One agent']) {
      expect(radio(mode).getAttribute('aria-checked')).toBe('false');
    }
    // No triage agent outside Auto-route.
    expect(screen.queryByRole('combobox', { name: 'Triage agent' })).toBeNull();
  });

  it('says when the server sets the default because the workspace has not', () => {
    render(
      <RoomRoutingSection
        routing={{ ...FOLLOWS_DEFAULT, mode: 'auto_route', source: 'server_default' }}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={hostWith()}
      />
    );
    expect(
      screen.getByText(
        'Auto-route. This room follows the default this server sets, since the workspace hasn’t chosen one.'
      )
    ).toBeTruthy();
    expect(radio('Workspace default (currently Auto-route)').getAttribute('aria-checked')).toBe(
      'true'
    );
  });

  it('shows a room with its own choice, and returns it to the default', async () => {
    const host = hostWith();
    render(
      <Saving
        initial={{ ...FOLLOWS_DEFAULT, mode: 'mentions_only', source: 'own' }}
        answer={() => ({ mode: 'follow_ups', source: 'workspace_default' })}
        host={host}
      />
    );
    expect(screen.getByText('Mentions only. This room’s own choice.')).toBeTruthy();
    expect(radio('Mentions only').getAttribute('aria-checked')).toBe('true');

    await userEvent.click(radio('Workspace default'));

    expect(host.setRouting).toHaveBeenCalledWith({ mode: 'default', agent: null });
    expect(
      await screen.findByText('Follow-ups. This room follows the workspace default.')
    ).toBeTruthy();
  });

  it('sets a mode of its own', async () => {
    const host = hostWith();
    render(
      <Saving
        initial={FOLLOWS_DEFAULT}
        answer={(change) => ({ mode: change.mode as RoomRouting['mode'], source: 'own' })}
        host={host}
      />
    );
    await userEvent.click(radio('Mentions only'));

    expect(host.setRouting).toHaveBeenCalledWith({ mode: 'mentions_only', agent: null });
    expect(await screen.findByText('Mentions only. This room’s own choice.')).toBeTruthy();
  });

  it('asks for the agent before setting One agent, then saves it by name', async () => {
    const host = hostWith();
    render(
      <Saving
        initial={FOLLOWS_DEFAULT}
        answer={() => ({ mode: 'one_agent', source: 'own', agent: AGENTS[1] ?? null })}
        host={host}
      />
    );
    await userEvent.click(radio('One agent'));

    expect(host.setRouting).not.toHaveBeenCalled();
    expect(screen.getByText('Pick the agent. Nothing changes until you do.')).toBeTruthy();

    await userEvent.click(screen.getByRole('combobox', { name: 'Agent for One agent' }));
    await userEvent.click(await screen.findByRole('option', { name: 'reviewer' }));

    expect(host.setRouting).toHaveBeenCalledWith({ mode: 'one_agent', agent: 'reviewer' });
    expect(await screen.findByText('One agent: reviewer. This room’s own choice.')).toBeTruthy();
  });

  it('drops an unpicked One agent without writing when the saved choice is taken again', async () => {
    const host = hostWith();
    render(
      <RoomRoutingSection
        routing={FOLLOWS_DEFAULT}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={host}
      />
    );
    await userEvent.click(radio('One agent'));
    await userEvent.click(radio('Workspace default (currently Follow-ups)'));

    expect(host.setRouting).not.toHaveBeenCalled();
    expect(radio('Workspace default (currently Follow-ups)').getAttribute('aria-checked')).toBe(
      'true'
    );
    expect(screen.queryByRole('combobox', { name: 'Agent for One agent' })).toBeNull();
  });

  it('keeps the triage agent picker for Auto-route', async () => {
    const host = hostWith();
    render(
      <RoomRoutingSection
        routing={{ ...FOLLOWS_DEFAULT, mode: 'auto_route', source: 'own' }}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={host}
      />
    );
    await userEvent.click(screen.getByRole('combobox', { name: 'Triage agent' }));
    await userEvent.click(await screen.findByRole('option', { name: 'helper' }));

    expect(host.setTriageAgent).toHaveBeenCalledWith('agent-helper');
    expect(host.setRouting).not.toHaveBeenCalled();
  });

  it('holds Auto-route where it cannot act, with the server’s reason', () => {
    const reason = 'Auto-route needs a decision service.';
    const { rerender } = render(
      <RoomRoutingSection
        routing={{ ...FOLLOWS_DEFAULT, autoRouteAvailable: false, autoRouteReason: reason }}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={hostWith()}
      />
    );
    expect(radio('Auto-route').hasAttribute('data-disabled')).toBe(true);
    expect(screen.getByText(new RegExp(`Not available here: ${reason}`))).toBeTruthy();

    // A room already on it may leave it, and is told it isn't working.
    rerender(
      <RoomRoutingSection
        routing={{
          ...FOLLOWS_DEFAULT,
          mode: 'auto_route',
          source: 'own',
          autoRouteAvailable: false,
          autoRouteReason: reason,
        }}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={hostWith()}
      />
    );
    expect(radio('Auto-route').hasAttribute('data-disabled')).toBe(false);
    expect(screen.getByText(`Auto-route can’t work here right now: ${reason}`)).toBeTruthy();
  });

  it('shows the setting held, with who may change it, to anyone else', () => {
    render(
      <RoomRoutingSection
        routing={FOLLOWS_DEFAULT}
        agents={AGENTS}
        canWrite={false}
        canChooseTriage={false}
        host={hostWith()}
      />
    );
    expect(radio('Mentions only').hasAttribute('data-disabled')).toBe(true);
    expect(screen.getByText('Only the room’s owner or a room admin can change this.')).toBeTruthy();
  });

  it('leaves the setting as it was when the server refuses, with its reason', async () => {
    const host = hostWith({
      setRouting: vi.fn(async () => {
        throw new Error('Only a room admin can change routing.');
      }),
    });
    render(
      <RoomRoutingSection
        routing={FOLLOWS_DEFAULT}
        agents={AGENTS}
        canWrite
        canChooseTriage
        host={host}
      />
    );
    await userEvent.click(radio('Mentions only'));

    expect(
      await screen.findByText('Not changed — Only a room admin can change routing.')
    ).toBeTruthy();
    await waitFor(() =>
      expect(radio('Workspace default (currently Follow-ups)').getAttribute('aria-checked')).toBe(
        'true'
      )
    );
  });
});
