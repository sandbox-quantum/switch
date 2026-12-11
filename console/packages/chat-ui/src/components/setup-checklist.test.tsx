import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { SetupChecklist } from './setup-checklist';

afterEach(cleanup);

describe('SetupChecklist', () => {
  it('marks a stage waiting on the person as their turn, not as one still turning', () => {
    const { container } = render(
      <SetupChecklist
        title="Setting up switch-buddy…"
        showTitle={false}
        stages={[
          { label: 'Getting Switch Cloud ready', state: 'done' },
          { label: 'Sign in to Codex', state: 'yours' },
          { label: 'Finalizing your buddy', state: 'next' },
        ]}
        note={null}
      />
    );
    const yours = container.querySelector('li[data-state="yours"]')!;
    expect(yours.textContent).toBe('Sign in to Codex · your turn');
    // Pulses gently, and holds still for someone who asked for less motion.
    const icon = yours.querySelector('svg')!;
    expect(icon.getAttribute('class')).toContain('animate-pulse');
    expect(icon.getAttribute('class')).toContain('motion-reduce:animate-none');
    expect(icon.getAttribute('class')).not.toContain('animate-spin');
    expect(screen.queryByText('· your turn', { exact: false })).toBeTruthy();
  });
});
