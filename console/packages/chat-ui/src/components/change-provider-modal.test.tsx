import { render, screen } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { Dialog, DialogContent } from '../primitives/dialog';
import { type ChangeProviderOption, ChangeProviderModal } from './change-provider-modal';

const options: ChangeProviderOption[] = [
  { id: 'codex', name: 'Codex', usable: true, tone: 'ok', line: 'Ready: Codex signed in' },
  {
    id: 'claude',
    name: 'Claude Code',
    usable: true,
    tone: 'ok',
    line: 'Ready: Claude Code signed in',
  },
  {
    id: 'cursor',
    name: 'Cursor',
    usable: false,
    tone: 'warning',
    line: "Cursor isn't installed here.",
  },
];

function renderModal(props: Partial<React.ComponentProps<typeof ChangeProviderModal>> = {}) {
  return render(
    <Dialog open={true} onOpenChange={vi.fn()}>
      <DialogContent>
        <ChangeProviderModal
          agentName="Builder"
          currentProviderId="claude"
          currentProviderName="Claude Code"
          machineName="laptop"
          options={options}
          optionsError={null}
          saving={false}
          saveError={null}
          onChange={vi.fn()}
          onClose={vi.fn()}
          {...props}
        />
      </DialogContent>
    </Dialog>
  );
}

describe('ChangeProviderModal', () => {
  it('says where the agent runs and what a change costs', () => {
    renderModal();
    expect(screen.getByText(/Change Builder's AI provider/)).toBeInTheDocument();
    expect(screen.getByText(/runs with Claude Code on laptop/)).toBeInTheDocument();
    expect(screen.getByText(/starts its conversations afresh/)).toBeInTheDocument();
  });

  it('lists the current provider first, not pickable, and one the machine lacks disabled', () => {
    renderModal();
    const rows = screen.getAllByRole('radio');
    expect(rows[0]).toHaveTextContent('Claude Code');
    expect(rows[0]).toHaveTextContent('Current');
    expect(rows[0]).toBeDisabled();
    expect(screen.getByRole('radio', { name: /Codex/ })).not.toBeDisabled();
    expect(screen.getByRole('radio', { name: /Cursor/ })).toBeDisabled();
  });

  it('switches to the provider picked', async () => {
    const onChange = vi.fn().mockResolvedValue(undefined);
    renderModal({ onChange });
    expect(screen.getByRole('button', { name: 'Switch provider' })).toBeDisabled();

    await userEvent.click(screen.getByRole('radio', { name: /Codex/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Switch to Codex' }));

    expect(onChange).toHaveBeenCalledWith('codex');
  });

  it('shows why the providers or the change failed', () => {
    renderModal({ options: null, optionsError: 'Could not read your machines.' });
    expect(screen.getByRole('alert')).toHaveTextContent('Could not read your machines.');
  });
});
