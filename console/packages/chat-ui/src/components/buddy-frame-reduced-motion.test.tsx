import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BuddyIntro } from '../model/first-run';
import { BuddyFrame } from './buddy-frame';

// Motion reads the setting once per page load, so this file asks for reduced
// motion before anything renders; `buddy-frame.test.tsx` covers the motion.
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query.includes('prefers-reduced-motion'),
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function frame(
  step: string,
  lines: string[],
  card: string | null,
  intro: BuddyIntro | null = null
) {
  return (
    <BuddyFrame
      step={step}
      title={`Step ${step}`}
      lines={lines}
      carriedLineId={null}
      lastLineId={null}
      cardDelay={2}
      exit={null}
      actions={null}
      leaving={false}
      header={null}
      footer={null}
      intro={intro}
    >
      {card === null ? null : <p>{card}</p>}
    </BuddyFrame>
  );
}

describe('BuddyFrame with reduced motion', () => {
  it('draws every line and the card at once, without typing or a delay', () => {
    render(frame('one', ['Hello there!', 'Here is the first step.'], 'The first card'));
    expect(screen.getByText('Hello there!')).toBeInTheDocument();
    expect(screen.getByText('Here is the first step.')).toBeInTheDocument();
    expect(screen.getByText('The first card')).toBeInTheDocument();
  });

  it('swaps the lines and the card at once when the step changes', () => {
    const { rerender } = render(frame('one', ['Hello there!'], 'The first card'));
    rerender(frame('two', ['On to the next one.'], 'The second card'));
    expect(screen.getByText('On to the next one.')).toBeInTheDocument();
    expect(screen.getByText('The second card')).toBeInTheDocument();
    expect(screen.queryByText('Hello there!')).toBeNull();
    expect(screen.queryByText('The first card')).toBeNull();
  });

  it("skips buddy's introduction and draws the lines and card at once", () => {
    render(
      frame('one', ['Hello there!'], 'The first card', {
        eyebrow: 'Welcome to Switch, Ada',
        heading: 'Meet Switch Buddy',
        text: 'Your personal assistant.',
      })
    );
    expect(screen.queryByText('Meet Switch Buddy')).toBeNull();
    expect(screen.getByText('Hello there!')).toBeInTheDocument();
    expect(screen.getByText('The first card')).toBeInTheDocument();
  });

  it('draws no card for a step without one', () => {
    render(frame('one', ['Just a line.'], null));
    expect(screen.getByText('Just a line.')).toBeInTheDocument();
    expect(screen.queryByRole('main')).toBeNull();
  });
});
