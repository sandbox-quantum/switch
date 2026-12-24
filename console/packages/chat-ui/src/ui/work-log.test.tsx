import { act, render, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DoneMark, formatElapsed, LiveElapsed, ThinkingIcon } from './work-log';

const NOW = Date.parse('2026-01-01T00:01:00Z');

describe('formatElapsed', () => {
  it('reads seconds, then minutes, then hours', () => {
    expect(formatElapsed(0)).toBe('0s');
    expect(formatElapsed(12_900)).toBe('12s');
    expect(formatElapsed(125_000)).toBe('2m 05s');
    expect(formatElapsed(3_780_000)).toBe('1h 03m');
  });
});

describe('LiveElapsed', () => {
  beforeEach(() => vi.useFakeTimers({ now: NOW }));
  afterEach(() => vi.useRealTimers());

  it('stays hidden for a quick step, then counts up each second', () => {
    const { container } = render(<LiveElapsed since={NOW - 1000} />);
    expect(container.textContent).toBe('');
    act(() => vi.advanceTimersByTime(1000));
    expect(container.textContent).toBe('2s');
    act(() => vi.advanceTimersByTime(10_000));
    expect(container.textContent).toBe('12s');
  });

  it('shows nothing without a start', () => {
    const { container } = render(<LiveElapsed since={null} />);
    act(() => vi.advanceTimersByTime(5000));
    expect(container.textContent).toBe('');
  });
});

describe('DoneMark', () => {
  it('says how long the step took when that was a second or more', () => {
    const { container } = render(<DoneMark duration={3400} />);
    expect(within(container).getByRole('img', { name: 'Done' })).toBeInTheDocument();
    expect(container.textContent).toBe('3s');
  });

  it('leaves out a duration under a second, or one not known', () => {
    const { container, rerender } = render(<DoneMark duration={400} />);
    expect(container.textContent).toBe('');
    rerender(<DoneMark duration={null} />);
    expect(container.textContent).toBe('');
    expect(within(container).getByRole('img', { name: 'Done' })).toBeInTheDocument();
  });
});

describe('ThinkingIcon', () => {
  it('breathes only while the agent is thinking', () => {
    const { container, rerender } = render(<ThinkingIcon active />);
    expect(container.querySelector('[data-slot="thinking-pulse"]')).not.toBeNull();
    rerender(<ThinkingIcon active={false} />);
    expect(container.querySelector('[data-slot="thinking-pulse"]')).toBeNull();
    expect(container.querySelector('svg')).not.toBeNull();
  });
});
