import { cleanup, render, screen, within } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Dialog, DialogContent } from '../primitives/dialog';
import { AgentPlacementModal, type PlacementMachine } from './agent-placement-modal';

const ready = (id: string, name: string) => ({
  id,
  name,
  usable: true,
  tone: 'ok' as const,
  line: '',
});
const missing = (id: string, name: string) => ({
  id,
  name,
  usable: false,
  tone: 'warning' as const,
  line: `${name} isn't installed here.`,
});

function machine(patch: Partial<PlacementMachine> & Pick<PlacementMachine, 'id' | 'name'>) {
  return {
    kind: 'console',
    state: 'online',
    rest: null,
    thisComputer: false,
    current: false,
    selectable: true,
    selectabilityTone: 'ok',
    selectabilityLine: '',
    namesake: null,
    providers: [ready('claude', 'Claude Code'), missing('codex', 'Codex')],
    ...patch,
  } satisfies PlacementMachine;
}

const MACHINES: PlacementMachine[] = [
  machine({ id: 'laptop', name: 'laptop', current: true }),
  machine({
    id: 'studio',
    name: 'studio',
    selectabilityTone: 'warning',
    selectabilityLine: 'No Claude Code here: runs with Codex instead.',
    providers: [missing('claude', 'Claude Code'), ready('codex', 'Codex')],
  }),
  machine({
    id: 'both',
    name: 'both',
    providers: [ready('claude', 'Claude Code'), ready('codex', 'Codex')],
  }),
  machine({
    id: 'off',
    name: 'off',
    state: 'offline',
    selectable: false,
    selectabilityTone: 'idle',
    selectabilityLine: 'Offline. Bring it online to move agents here.',
  }),
];

afterEach(cleanup);

function renderWizard(
  onSave = vi.fn(async () => {}),
  machines = MACHINES,
  onSetUpProviders = vi.fn()
) {
  render(
    <Dialog open onOpenChange={vi.fn()}>
      <DialogContent>
        <AgentPlacementModal
          agentName="pm-agent"
          currentProviderId="claude"
          workingDirectory="/work/pm"
          machines={machines}
          machinesError={null}
          saving={false}
          saveError={null}
          onSave={onSave}
          onClose={vi.fn()}
          onSetUpProviders={onSetUpProviders}
        />
      </DialogContent>
    </Dialog>
  );
  return onSave;
}

const radio = (name: RegExp) => screen.getByRole('radio', { name });
const button = (name: string) => screen.getByRole('button', { name });

describe('AgentPlacementModal', () => {
  it('starts on the device it runs on, and lists the ones that cannot take it without letting them be picked', () => {
    renderWizard();
    expect(screen.getByText(/Step 1 of 2/)).toBeInTheDocument();
    expect(radio(/laptop/)).toHaveAttribute('aria-checked', 'true');
    expect(within(radio(/laptop/)).getByText('Current')).toBeInTheDocument();
    expect(radio(/off/)).toBeDisabled();
    expect(radio(/studio/)).toHaveTextContent('No Claude Code here: runs with Codex instead.');
  });

  it('switches the provider on the same device', async () => {
    const user = userEvent.setup();
    const onSave = renderWizard();
    await user.click(radio(/both/));
    await user.click(radio(/laptop/));
    await user.click(button('Next'));
    expect(screen.getByText(/Step 2 of 2/)).toBeInTheDocument();
    expect(button('Save')).toBeDisabled();
    expect(radio(/Codex/)).toBeDisabled();
    await user.click(button('Back'));
    await user.click(radio(/both/));
    await user.click(button('Next'));
    await user.click(radio(/Codex/));
    expect(screen.getByText(/don't\s+move/)).toBeInTheDocument();
    await user.click(button('Move and switch to Codex'));
    expect(onSave).toHaveBeenCalledWith({ machineId: 'both', providerId: 'codex' });
  });

  it('moves keeping the provider where the device runs it', async () => {
    const user = userEvent.setup();
    const onSave = renderWizard();
    await user.click(radio(/both/));
    await user.click(button('Next'));
    expect(radio(/Claude Code/)).toHaveAttribute('aria-checked', 'true');
    await user.click(button('Move'));
    expect(onSave).toHaveBeenCalledWith({ machineId: 'both', providerId: null });
  });

  it('moves to a device without its provider by switching to one that runs there', async () => {
    const user = userEvent.setup();
    const onSave = renderWizard();
    await user.click(radio(/studio/));
    await user.click(button('Next'));
    expect(radio(/Codex/)).toHaveAttribute('aria-checked', 'true');
    expect(radio(/Claude Code/)).toBeDisabled();
    await user.click(button('Move and switch to Codex'));
    expect(onSave).toHaveBeenCalledWith({ machineId: 'studio', providerId: 'codex' });
  });

  it('says nothing under a device or provider ready to take it', async () => {
    const user = userEvent.setup();
    renderWizard();
    expect(radio(/laptop/)).toHaveTextContent(/Online$/);
    await user.click(button('Next'));
    expect(radio(/Claude Code/)).toHaveTextContent(/^Claude CodeCurrent$/);
  });

  it('points to Settings → AI providers for a provider not set up yet', async () => {
    const user = userEvent.setup();
    const onSetUpProviders = vi.fn();
    renderWizard(
      vi.fn(async () => {}),
      MACHINES,
      onSetUpProviders
    );
    await user.click(button('Next'));
    await user.click(button('Settings → AI providers'));
    expect(onSetUpProviders).toHaveBeenCalled();
  });

  it('does not go on from the device it runs on once that device cannot take it', () => {
    renderWizard(
      vi.fn(async () => {}),
      [
        machine({
          id: 'laptop',
          name: 'laptop',
          current: true,
          state: 'offline',
          selectable: false,
          selectabilityTone: 'idle',
          selectabilityLine: 'Offline. Bring it online to move agents here.',
        }),
        MACHINES[2]!,
      ]
    );
    expect(radio(/laptop/)).toBeDisabled();
    expect(radio(/laptop/)).toHaveAttribute('aria-checked', 'false');
    expect(button('Next')).toBeDisabled();
  });
});
