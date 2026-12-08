import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { BuddyFrame, BuddyFrameBackdrop, type BuddyFrameProps, firstRunShown } from './buddy-frame';

afterEach(cleanup);

function frame(overrides: Partial<BuddyFrameProps>) {
  return (
    <BuddyFrame
      step="one"
      title="Step one"
      lines={['Hello there!', 'Here is the first step.']}
      carriedLineId={null}
      lastLineId={null}
      cardDelay={0}
      exit={null}
      actions={null}
      leaving={false}
      header={<p>The app's header</p>}
      footer={<p>The app's footer</p>}
      intro={null}
      {...overrides}
    >
      {overrides.children === undefined ? <p>The first card</p> : overrides.children}
    </BuddyFrame>
  );
}

// Without `matchMedia`, motion takes it that the person wants motion: buddy
// types. `buddy-frame-reduced-motion.test.tsx` covers reduced motion.
const INTRO = {
  eyebrow: 'Welcome to Switch, Ada',
  heading: 'Meet Switch Buddy',
  text: 'Your personal assistant.',
};

describe('BuddyFrame', () => {
  it('draws only the background while the first page loads, so that page makes its own entrance', () => {
    expect(firstRunShown()).toBe(false);
    render(<BuddyFrameBackdrop header={<p>The app's header</p>} />);
    expect(screen.queryByText("The app's header")).toBeNull();
    expect(firstRunShown()).toBe(false);
  });

  it('has buddy say its lines in turn, then shows the card, between the app’s header and footer', async () => {
    render(frame({}));
    expect(screen.getByRole('heading', { name: 'Step one' })).toBeInTheDocument();
    expect(screen.getByText("The app's header")).toBeInTheDocument();
    expect(screen.getByText("The app's footer")).toBeInTheDocument();
    expect(screen.queryByText('The first card')).toBeNull();
    expect(
      await screen.findByText('Here is the first step.', undefined, {
        timeout: 3000,
      })
    ).toBeInTheDocument();
    expect(
      await screen.findByText('The first card', undefined, { timeout: 3000 })
    ).toBeInTheDocument();
  });

  it('draws the backdrop with the app’s header once a frame has been on screen', () => {
    render(frame({}));
    cleanup();
    expect(firstRunShown()).toBe(true);
    render(<BuddyFrameBackdrop header={<p>The app's header</p>} />);
    expect(screen.getByText("The app's header")).toBeInTheDocument();
  });

  it('swaps the lines and the card when the step changes', async () => {
    const { rerender } = render(frame({ lines: ['Hello there!'] }));
    expect(
      await screen.findByText('The first card', undefined, { timeout: 3000 })
    ).toBeInTheDocument();
    rerender(
      frame({
        step: 'two',
        title: 'Step two',
        lines: ['On to the next one.'],
        children: <p>The second card</p>,
      })
    );
    expect(
      await screen.findByText('The second card', undefined, { timeout: 3000 })
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Hello there!')).toBeNull());
    expect(screen.queryByText('The first card')).toBeNull();
  });

  it('offers the way out and the step’s buttons it is given', () => {
    const onExit = vi.fn();
    render(
      frame({
        exit: { label: 'Skip for now', onExit },
        actions: <button type="button">Back</button>,
      })
    );
    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }));
    expect(onExit).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Back' })).toBeInTheDocument();
  });

  it('introduces buddy centre stage, then has it say its lines and shows the card', async () => {
    render(frame({ intro: INTRO }));
    expect(screen.getByText('Meet Switch Buddy')).toBeInTheDocument();
    expect(screen.getByText('Welcome to Switch, Ada')).toBeInTheDocument();
    expect(screen.queryByText('Hello there!')).toBeNull();
    expect(screen.queryByText('The first card')).toBeNull();
    expect(
      await screen.findByText('The first card', undefined, { timeout: 10000 })
    ).toBeInTheDocument();
    expect(screen.getByText('Hello there!')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Meet Switch Buddy')).toBeNull());
  }, 15000);
});
